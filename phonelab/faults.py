"""Crash, ANR, kernel ring-buffer, GPU, and external signature fault capture and diffing."""
from __future__ import annotations

import argparse
import atexit
import datetime as dt
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from .driver_stats import logcat_line_mono_ns
from .handoff import (
    FAILURE_CAPTURE_FAILURE,
    FAILURE_SUSPECTED_DRIVER_FAULT,
    classify_failure_outcome,
)
from .lock import (
    ENV_LEASE_DEVICE,
    ENV_LEASE_GENERATION,
    ENV_LEASE_OWNER,
    LockError,
    _NOFOLLOW,
    _pgid_is_alive,
    _read_json_nofollow,
    _sanitize_key,
    _terminate_and_confirm_quiescence,
    resolve_lock_dir,
)
from .vitals import _add_optional_flag, _parse_probe_output, _safe_shell, parse_devfreq, redact_obj, redact_text

SIGNATURE_TABLE_SCHEMAS = ("phonelab.fault-signatures.v1", "smoky.fault-signatures.v1")
VALID_VERDICTS = ("clean", "fault", "unavailable")
_VALID_RULE_SOURCES = ("kernel", "kmsg", "dmesg", "logcat", "dropbox", "pvr")
_FORBIDDEN_CODE_KEYS = frozenset({"callable", "code", "eval", "exec", "handler", "import", "module", "plugin", "python", "script"})
_MAX_SIGNATURE_FILE_BYTES = 2 * 1024 * 1024

_LOGCAT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("fatal_exception", re.compile(r"FATAL EXCEPTION", re.I)),
    ("native_signal", re.compile(r"\b(?:SIGSEGV|SIGABRT|SIGBUS|SIGILL)\b")),
    ("anr", re.compile(r"\bANR in\b")),
    ("vulkan_device_lost", re.compile(r"VK_ERROR_DEVICE_LOST")),
    ("gpu_fault", re.compile(r"\bGPU\s+fault\b", re.I)),
    ("hwr", re.compile(r"\bHWR\b")),
    ("fence_timeout", re.compile(r"\bFence\s+timeout\b", re.I)),
    (
        "gpu_driver_error",
        re.compile(
            r"(?:rgx.*error|pvr_k:\(error\)|pvr.*error|mali.*(?:fault|error)|"
            r"kgsl.*(?:fault|error|hang)|adreno.*(?:fault|error)|gpu.*(?:hang|reset|error)|"
            r"powervr.*error|iommu.*fault)",
            re.I,
        ),
    ),
)

# Every `gpu_driver_error` alternative starts with one of these; checking first keeps full-buffer scans fast.
_GPU_DRIVER_WORDS = ("rgx", "pvr", "mali", "kgsl", "adreno", "gpu", "powervr", "iommu")

_KERNEL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("hwr", re.compile(r"\bHWR\b|hardware\s+recovery|rgx.*recover", re.I)),
    ("mmu_fault", re.compile(r"\bmmu\b.*fault|page\s+fault|iommu.*fault|\bgpu\s+fault\b", re.I)),
    ("watchdog", re.compile(r"\bwatchdog\b|soft\s+lockup|hard\s+lockup|\bhung_task\b|\bwdt\b", re.I)),
    (
        "gpu_error",
        re.compile(r"pvr_k:\(error\)|rgx.*error|mali.*error|kgsl.*(?:error|hang)|fence\s+timeout", re.I),
    ),
)

_KMSG_LINE_RE = re.compile(r"^(\d+),(\d+),(\d+),([^;]*);(.*)$")
_DMESG_LINE_RE = re.compile(r"^\[\s*([\d.]+)\]\s*(.*)$")
_DMESG_DROPPED_RE = re.compile(
    r"(?:\bdropped\s+\d+\s+(?:messages?|lines?|records?)\b"
    r"|\blost\s+\d+\s+(?:messages?|lines?|records?)\b"
    r"|---\s*dropped\s*---"
    r"|ring\s+buffer\s+overflow)",
    re.I,
)
_DROPBOX_ENTRY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+(\S+)\s+\(([^)]*)\)")

_MAX_MATCHED_LINES = 200
_MAX_BUFFER_RECORDS = 1000
_MAX_LOGCAT_LINES = 50_000
_FULL_LOGCAT_TIMEOUT_S = 60.0
# Firmware hang reports can arrive only through `kernel`, which unrooted shells can still read via logcat.
LOGCAT_FAULT_BUFFERS = "crash,kernel,main,system"
# Buffers that are normally empty, so a first entry inside the window is not evidence of rollover.
_QUIET_LOGCAT_BUFFERS = ("crash", "kernel")

# `logcat -v threadtime -v year -v zone`: `2026-12-13 12:00:00.123 +0000  pid  tid L tag: msg`
_LOGCAT_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\d* ([+-]\d{4})\s")
_LOGCAT_BUFFER_RE = re.compile(r"^-+ beginning of (\S+)")
_LOGCAT_OVERFLOW_RE = re.compile(
    r"read:\s*unexpected EOF|ring\s+buffer\s+overflow|dropped\s+\d+\s+log\s+entries|logcat.*overflow",
    re.I,
)
_STDERR_EOF_RE = re.compile(r"unexpected EOF|read failure|overflow|disconnected", re.I)

# Environment dumps name GPU/driver variables (false `gpu_driver_error` hits) and can carry tokens.
# Numeric values do not count, so `STATUS=0x1 ADDR=0x2 CTX=3` register dumps are still scanned.
_ENV_ASSIGN_RE = re.compile(r"\b[A-Z][A-Z0-9_]{2,}=(?!(?:0[xX])?[0-9a-fA-F]+\b)[^\s,]")
_ENV_SECRET_RE = re.compile(r"\b[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_?KEY|PRIVATE_KEY)[A-Z0-9_]*=\S")
# One-variable-per-line dumps: the whole message is `NAME=value`, so `fault: TYPE_X=...` never qualifies.
_ENV_ONLY_LINE_RE = re.compile(
    r"^(?:\S+\s+){3,5}[VDIWEF]\s+[^:]*:\s*(?:export\s+)?(?:PATH|HOME|[A-Z][A-Z0-9]*_[A-Z0-9_]+)="
    r"(?!(?:0[xX])?[0-9a-fA-F]+\s*$)\S+\s*$"
)


class FaultsError(Exception):
    """Fault capture or signature table validation error."""


def _reject_executable_fields(obj: dict[str, Any], where: str) -> None:
    bad = sorted(k for k in obj if str(k).lower() in _FORBIDDEN_CODE_KEYS)
    if bad:
        raise FaultsError(
            f"executable/plugin fields {bad} are forbidden in pure-data fault signature tables ({where})"
        )


def load_signature_table(source: str | Path | dict[str, Any]) -> dict[str, Any]:
    """Load and validate one pure-JSON external fault-signature table (zero code execution)."""
    if isinstance(source, (str, Path)):
        p = Path(source)
        if p.is_symlink():
            raise FaultsError(f"signature table must not be a symlink: {p}")
        if not p.is_file():
            raise FaultsError(f"signature table not found: {p}")
        raw_bytes = p.read_bytes()
        if len(raw_bytes) > _MAX_SIGNATURE_FILE_BYTES:
            raise FaultsError(f"signature table exceeds {_MAX_SIGNATURE_FILE_BYTES} bytes: {p}")
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise FaultsError(f"invalid signature JSON in {p}: {exc}") from None
        label = p.name
    elif isinstance(source, dict):
        if (
            isinstance(source.get("sha256"), str)
            and isinstance(source.get("rules"), list)
            and all(isinstance(r, dict) and hasattr(r.get("compiled"), "search") for r in source["rules"])
        ):
            return source
        data = source
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
        sha256 = hashlib.sha256(canonical).hexdigest()
        label = "<inline>"
    else:
        raise FaultsError(f"unsupported signature table input: {type(source).__name__}")

    if not isinstance(data, dict):
        raise FaultsError(f"signature table {label} must be a JSON object")
    _reject_executable_fields(data, label)

    schema = data.get("schema", "phonelab.fault-signatures.v1")
    if not isinstance(schema, str) or schema not in SIGNATURE_TABLE_SCHEMAS:
        raise FaultsError(f"unsupported signature table schema {schema!r} in {label}")

    raw_version = data.get("version")
    if raw_version is None or (isinstance(raw_version, str) and not raw_version.strip()):
        raise FaultsError(f"signature table {label} must declare a non-empty 'version'")
    version = str(raw_version).strip()

    table_domain = str(data.get("domain") or "custom").strip()
    if not table_domain:
        table_domain = "custom"

    raw_rules = data.get("signatures") if "signatures" in data else data.get("rules")
    if not isinstance(raw_rules, list) or not raw_rules:
        raise FaultsError(f"signature table {label} must contain a non-empty 'signatures' list")

    compiled_rules: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    domains: set[str] = set()
    for idx, rule in enumerate(raw_rules):
        where = f"{label} rule[{idx}]"
        if not isinstance(rule, dict):
            raise FaultsError(f"{where} must be a JSON object")
        _reject_executable_fields(rule, where)

        rule_id = str(rule.get("id") or "").strip()
        if not rule_id:
            raise FaultsError(f"{where} missing non-empty 'id'")
        if rule_id in seen_ids:
            raise FaultsError(f"{where} duplicate signature id {rule_id!r}")
        seen_ids.add(rule_id)

        rule_source = str(rule.get("source") or "").strip().lower()
        if rule_source not in _VALID_RULE_SOURCES:
            raise FaultsError(f"{where} unsupported source {rule_source!r}; expected one of {_VALID_RULE_SOURCES}")

        raw_pat = rule.get("regex") if "regex" in rule else rule.get("pattern")
        if not isinstance(raw_pat, str) or not raw_pat:
            raise FaultsError(f"{where} missing non-empty 'pattern' or 'regex'")

        flags = 0
        if bool(rule.get("case_insensitive", False)) or "i" in str(rule.get("flags") or "").lower():
            flags |= re.IGNORECASE
        try:
            compiled = re.compile(raw_pat, flags)
        except re.error as exc:
            raise FaultsError(f"{where} invalid regex {raw_pat!r}: {exc}") from None

        severity = str(rule.get("severity") or "error").strip().lower()
        if severity not in ("fatal", "critical", "error", "warning", "info"):
            raise FaultsError(f"{where} invalid severity {severity!r}")

        domain = str(rule.get("domain") or table_domain).strip() or table_domain
        domains.add(domain)
        compiled_rules.append(
            {
                "id": rule_id,
                "source": rule_source,
                "pattern": raw_pat,
                "compiled": compiled,
                "severity": severity,
                "domain": domain,
                "table_sha256": sha256,
                "table_version": version,
            }
        )

    return {
        "schema": schema,
        "version": version,
        "domain": table_domain,
        "domains": sorted(domains),
        "sha256": sha256,
        "rule_count": len(compiled_rules),
        "rules": compiled_rules,
    }


def load_signature_tables(
    sources: Sequence[str | Path | dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Load zero or more external JSON fault-signature tables."""
    if not sources:
        return []
    return [load_signature_table(src) for src in sources]


def _signature_tables_metadata(tables: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    meta: list[dict[str, Any]] = []
    for t in tables:
        sha = str(t["sha256"])
        if sha in seen:
            continue
        seen.add(sha)
        meta.append(
            {
                "schema": t["schema"],
                "version": t["version"],
                "domain": t["domain"],
                "domains": list(t.get("domains") or [t["domain"]]),
                "sha256": sha,
                "rule_count": t["rule_count"],
            }
        )
    return meta


def _canonical_source_for_rule(rule_source: str) -> str:
    return "kernel" if rule_source in ("kernel", "kmsg", "dmesg") else rule_source


def is_env_dump_line(line: str) -> bool:
    """True for environment-variable dump lines, which must never be scanned or stored."""
    if "=" not in line:
        return False
    return bool(
        _ENV_SECRET_RE.search(line)
        or _ENV_ONLY_LINE_RE.search(line)
        or len(_ENV_ASSIGN_RE.findall(line)) >= 3
    )


def find_process_exit_ns(text: str, package: str, pid: int, *, since_ns: int) -> int | None:
    """Device time at which `logcat -v monotonic` output reports that `pid` of `package` ended.

    Only completed exits count: ActivityManager "Killing" lines state intent and are ignored.
    Returns the timestamp alone, never the log line.
    """
    exit_re = re.compile(
        rf"\bActivityManager\s*:\s*Process {re.escape(package)} \(pid {pid}\) has died\b"
        rf"|\bZygote\s*:\s*Process {pid} exited (?:cleanly|due to signal)\b"
    )
    for line in text.splitlines():
        ns = logcat_line_mono_ns(line)
        if ns is not None and ns >= since_ns and exit_re.search(line):
            return ns
    return None


def _logcat_ts(line: str) -> float | None:
    """Device epoch seconds of one logcat line, or None when it carries no year+zone timestamp."""
    m = _LOGCAT_TS_RE.match(line)
    if not m:
        return None
    try:
        return dt.datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M:%S.%f %z").timestamp()
    except ValueError:
        return None


def _evaluate_signatures_on_snapshot(
    snap: dict[str, Any],
    tables: Sequence[dict[str, Any]],
    *,
    adb: Any = None,
) -> list[dict[str, Any]]:
    """Apply pure-data signature rules against a captured or loaded fault snapshot."""
    if not tables:
        return []
    matches: list[dict[str, Any]] = []

    logcat = snap.get("logcat") or {}
    dropbox = snap.get("dropbox") or {}
    kernel = snap.get("kernel") or {}
    pvr = snap.get("pvr") or {}

    k_source = str(kernel.get("source") or "none")
    stream_records: dict[str, tuple[bool, list[tuple[Any, Any, str]]]] = {
        "logcat": (
            bool(logcat.get("readable")),
            [(None, None, ln) for ln in (logcat.get("lines") or [m.get("line", "") for m in logcat.get("matches", [])])],
        ),
        "dropbox": (
            bool(dropbox.get("readable")),
            [
                (None, None, f"{e.get('timestamp', '')} {e.get('tag', '')} ({e.get('detail', '')})".strip())
                for e in (dropbox.get("entries") or [])
            ],
        ),
        "kernel": (
            bool(kernel.get("readable")),
            [
                (
                    rec.get("seq"),
                    rec.get("timestamp_s")
                    if rec.get("timestamp_s") is not None
                    else (round(rec["usec"] / 1e6, 6) if isinstance(rec.get("usec"), int) else None),
                    str(rec.get("line") or ""),
                )
                for rec in (kernel.get("records") or kernel.get("events") or [])
            ],
        ),
        "pvr": (
            bool(pvr.get("readable")),
            [(None, None, ln) for ln in (pvr.get("raw_lines") or pvr.get("lines") or [])],
        ),
    }

    for table in tables:
        for rule in table["rules"]:
            r_src = rule["source"]
            if r_src == "kmsg" and k_source != "kmsg":
                continue
            if r_src == "dmesg" and k_source != "dmesg":
                continue
            canon_src = _canonical_source_for_rule(r_src)
            readable, rows = stream_records[canon_src]
            if not readable:
                continue
            pat: re.Pattern[str] = rule["compiled"]
            # Keep the newest hits per rule so old buffer content can never crowd out a new fault.
            rule_hits: deque[dict[str, Any]] = deque(maxlen=_MAX_MATCHED_LINES)
            for seq_val, ts_val, ln in rows:
                if pat.search(ln):
                    rule_hits.append(
                        {
                            "id": rule["id"],
                            "domain": rule["domain"],
                            "severity": rule["severity"],
                            "source": canon_src,
                            "seq": seq_val,
                            "timestamp_s": _logcat_ts(ln) if canon_src == "logcat" else ts_val,
                            "line": redact_text(ln, adb),
                            "table_sha256": rule["table_sha256"],
                        }
                    )
            matches.extend(rule_hits)
    return matches


def parse_logcat_faults(text: str, *, adb: Any = None) -> dict:
    """Scan logcat output for Java crashes, native signals, ANRs, and GPU faults.

    `buffers` maps each log buffer to the device time of its oldest retained line, which is how
    `diff_fault_snapshots` proves the buffer still reaches back to the "before" snapshot.
    """
    counts: dict[str, int] = {name: 0 for name, _ in _LOGCAT_PATTERNS}
    matches: deque[dict[str, str]] = deque(maxlen=_MAX_MATCHED_LINES)
    clean_lines: list[str] = []
    lines = text.splitlines()
    buffers: dict[str, float] = {}
    pending_buffer: str | None = "unknown"
    env_lines_excluded = 0

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        m_buf = _LOGCAT_BUFFER_RE.match(line)
        if m_buf:
            pending_buffer = m_buf.group(1)
            continue
        if "phonelab.drain" in line and ("START:" in line or "END:" in line):
            continue
        if pending_buffer is not None and (ts := _logcat_ts(line)) is not None:
            buffers.setdefault(pending_buffer, ts)
            pending_buffer = None
        if is_env_dump_line(line):
            env_lines_excluded += 1
            continue
        redacted = redact_text(line, adb)
        clean_lines.append(redacted)
        matched_cat: str | None = None
        low = line.lower()
        gpu_line = any(word in low for word in _GPU_DRIVER_WORDS)
        for cat, pat in _LOGCAT_PATTERNS:
            if (gpu_line or cat != "gpu_driver_error") and pat.search(line):
                counts[cat] += 1
                if matched_cat is None:
                    matched_cat = cat
        if matched_cat is not None:
            matches.append({"category": matched_cat, "line": redacted})

    return {
        "readable": True,
        "lines_scanned": len(lines),
        "env_lines_excluded": env_lines_excluded,
        "buffers": buffers,
        "total_matches": len(matches) if sum(counts.values()) <= _MAX_MATCHED_LINES else sum(counts.values()),
        "counts": counts,
        "matches": list(matches),
        "lines": clean_lines,
    }


def parse_dropbox(text: str, *, adb: Any = None) -> dict:
    """Parse `dumpsys dropbox` summary for ANR, native crash, and tombstone entries."""
    counts = {"anr": 0, "native_crash": 0, "tombstone": 0, "crash": 0}
    entries: list[dict[str, str]] = []

    for raw in text.splitlines():
        line = raw.strip()
        m = _DROPBOX_ENTRY_RE.match(line)
        if not m:
            continue
        ts_str, tag, detail = m.groups()
        tag_low = tag.lower()
        if "anr" in tag_low:
            counts["anr"] += 1
        elif "native_crash" in tag_low:
            counts["native_crash"] += 1
        elif "tombstone" in tag_low:
            counts["tombstone"] += 1
        elif "crash" in tag_low:
            counts["crash"] += 1
        entries.append(
            {
                "timestamp": ts_str,
                "tag": redact_text(tag, adb),
                "detail": redact_text(detail, adb),
            }
        )

    return {
        "readable": True,
        "total_entries": len(entries),
        "counts": counts,
        "entries": entries[-_MAX_MATCHED_LINES:],
    }


def parse_kmsg(text: str, *, adb: Any = None) -> dict:
    """Parse `/dev/kmsg` `prio,seq,usec,flags;msg` lines with monotonic sequence/timestamp metadata."""
    seqs: list[int] = []
    usecs: list[int] = []
    internal_seq_gaps: list[list[int]] = []
    seq_regression = False
    counts: dict[str, int] = {name: 0 for name, _ in _KERNEL_PATTERNS}
    events: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []

    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        if not line or line.startswith(" "):
            continue
        m = _KMSG_LINE_RE.match(line)
        if not m:
            continue
        _prio, seq_s, usec_s, _flags, msg = m.groups()
        seq = int(seq_s)
        usec = int(usec_s)
        if seqs:
            prev_seq = seqs[-1]
            if seq < prev_seq:
                seq_regression = True
            elif seq > prev_seq + 1:
                internal_seq_gaps.append([prev_seq, seq])
        seqs.append(seq)
        usecs.append(usec)

        redacted_msg = redact_text(msg.strip(), adb)
        records.append(
            {
                "seq": seq,
                "usec": usec,
                "timestamp_s": round(usec / 1e6, 6),
                "line": redacted_msg,
            }
        )

        matched_cat: str | None = None
        for cat, pat in _KERNEL_PATTERNS:
            if pat.search(msg):
                counts[cat] += 1
                if matched_cat is None:
                    matched_cat = cat
        if matched_cat is not None and len(events) < _MAX_MATCHED_LINES:
            events.append(
                {
                    "seq": seq,
                    "usec": usec,
                    "category": matched_cat,
                    "line": redacted_msg,
                }
            )

    if not seqs:
        return {
            "readable": False,
            "source": "kmsg",
            "min_seq": None,
            "max_seq": None,
            "min_ts_s": None,
            "max_ts_s": None,
            "internal_seq_gaps": [],
            "seq_regression": False,
            "counts": counts,
            "events": [],
            "records": [],
        }

    return {
        "readable": True,
        "source": "kmsg",
        "min_seq": min(seqs),
        "max_seq": max(seqs),
        "min_ts_s": round(min(usecs) / 1e6, 6),
        "max_ts_s": round(max(usecs) / 1e6, 6),
        "internal_seq_gaps": internal_seq_gaps,
        "seq_regression": seq_regression,
        "tail_anchor": f"{records[-1]['seq']}:{records[-1]['line']}",
        "counts": counts,
        "events": events,
        "records": records[-_MAX_BUFFER_RECORDS:],
    }


def parse_dmesg(text: str, *, adb: Any = None) -> dict:
    """Parse `dmesg` lines with monotonic timestamps, tail anchors, and dropped-record detection."""
    counts: dict[str, int] = {name: 0 for name, _ in _KERNEL_PATTERNS}
    events: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    timestamps: list[float] = []
    internal_gap_detected = False
    clock_regression = False
    valid_lines = 0

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if "operation not permitted" in low or "permission denied" in low or "klogctl" in low:
            return {
                "readable": False,
                "source": "dmesg",
                "min_seq": None,
                "max_seq": None,
                "min_ts_s": None,
                "max_ts_s": None,
                "internal_gap_detected": False,
                "clock_regression": False,
                "tail_anchor": None,
                "counts": counts,
                "events": [],
                "records": [],
            }
        valid_lines += 1
        m = _DMESG_LINE_RE.match(line)
        ts_s = float(m.group(1)) if m else None
        msg = m.group(2) if m else line
        if _DMESG_DROPPED_RE.search(line):
            internal_gap_detected = True
        if ts_s is not None:
            if timestamps and ts_s + 1e-3 < timestamps[-1]:
                clock_regression = True
            timestamps.append(ts_s)

        redacted_msg = redact_text(msg.strip(), adb)
        records.append({"seq": None, "timestamp_s": ts_s, "line": redacted_msg})

        matched_cat: str | None = None
        for cat, pat in _KERNEL_PATTERNS:
            if pat.search(msg):
                counts[cat] += 1
                if matched_cat is None:
                    matched_cat = cat
        if matched_cat is not None and len(events) < _MAX_MATCHED_LINES:
            events.append(
                {
                    "seq": None,
                    "timestamp_s": ts_s,
                    "category": matched_cat,
                    "line": redacted_msg,
                }
            )

    if valid_lines == 0:
        return {
            "readable": False,
            "source": "dmesg",
            "min_seq": None,
            "max_seq": None,
            "min_ts_s": None,
            "max_ts_s": None,
            "internal_gap_detected": False,
            "clock_regression": False,
            "tail_anchor": None,
            "counts": counts,
            "events": [],
            "records": [],
        }

    last_rec = records[-1]
    tail_anchor = f"{last_rec['timestamp_s']}:{last_rec['line']}"
    return {
        "readable": True,
        "source": "dmesg",
        "min_seq": None,
        "max_seq": None,
        "min_ts_s": timestamps[0] if timestamps else None,
        "max_ts_s": timestamps[-1] if timestamps else None,
        "internal_gap_detected": internal_gap_detected,
        "clock_regression": clock_regression,
        "tail_anchor": tail_anchor,
        "counts": counts,
        "events": events,
        "records": records[-_MAX_BUFFER_RECORDS:],
    }


def parse_pvr_debug_dump(text: str, *, adb: Any = None) -> dict:
    """Parse `/proc/pvr/gpu00/debug_dump` for HWR and Recovery counters/events."""
    if not text or not text.strip():
        return {
            "readable": False,
            "present": False,
            "hwr_count": None,
            "recovery_count": None,
            "lockup_detected": False,
            "lines": [],
            "raw_lines": [],
        }
    low = text.lower()
    if "permission denied" in low or "no such file" in low:
        return {
            "readable": False,
            "present": "permission denied" in low,
            "hwr_count": None,
            "recovery_count": None,
            "lockup_detected": False,
            "lines": [],
            "raw_lines": [],
        }

    hwr_explicit: int | None = None
    rec_explicit: int | None = None
    hwr_lines = 0
    rec_lines = 0
    lockup = False
    matched_lines: list[str] = []
    raw_lines: list[str] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        redacted = redact_text(line, adb)
        raw_lines.append(redacted)
        m_hwr = re.search(r"\bHWR\s*(?:Count|s)?\s*[:=]\s*(\d+)", line, re.I)
        if m_hwr:
            val = int(m_hwr.group(1))
            hwr_explicit = max(hwr_explicit or 0, val)
        elif re.search(r"\bHWR\b", line):
            hwr_lines += 1

        m_rec = re.search(r"\bRecover(?:y|ies)\s*(?:Count)?\s*[:=]\s*(\d+)", line, re.I)
        if m_rec:
            val = int(m_rec.group(1))
            rec_explicit = max(rec_explicit or 0, val)
        elif re.search(r"\bRecovery\b", line, re.I):
            rec_lines += 1

        if re.search(r"(?:gpu\s+lockup|hwr\s+in\s+progress|firmware\s+unresponsive|rgxfw_err|wedged)", line, re.I):
            lockup = True

        if re.search(r"(?:\bHWR\b|\bRecovery\b|lockup|unresponsive|rgxfw_err|fault)", line, re.I):
            if len(matched_lines) < _MAX_MATCHED_LINES:
                matched_lines.append(redacted)

    hwr_count = hwr_explicit if hwr_explicit is not None else hwr_lines
    recovery_count = rec_explicit if rec_explicit is not None else rec_lines
    return {
        "readable": True,
        "present": True,
        "hwr_count": hwr_count,
        "recovery_count": recovery_count,
        "lockup_detected": lockup,
        "lines": matched_lines,
        "raw_lines": raw_lines[-_MAX_BUFFER_RECORDS:],
    }


def _read_cursor(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_cursor(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _anchor_present_in_records(anchor: str | None, records: Sequence[dict[str, Any]]) -> bool:
    if not anchor:
        return True
    for rec in records:
        key = (
            f"{rec.get('seq')}:{rec.get('line')}"
            if rec.get("seq") is not None
            else f"{rec.get('timestamp_s')}:{rec.get('line')}"
        )
        if key == anchor:
            return True
    return False


def _compute_domain_verdicts(
    tables: Sequence[dict[str, Any]],
    source_verdicts: dict[str, str],
    matched_domains: set[str],
) -> dict[str, str]:
    domain_sources: dict[str, set[str]] = {}
    for table in tables:
        for rule in table["rules"]:
            domain_sources.setdefault(rule["domain"], set()).add(_canonical_source_for_rule(rule["source"]))

    verdicts: dict[str, str] = {}
    for domain in sorted(domain_sources):
        if domain in matched_domains:
            verdicts[domain] = "fault"
            continue
        req_sources = domain_sources[domain]
        if any(source_verdicts.get(src) == "unavailable" for src in req_sources):
            verdicts[domain] = "unavailable"
        else:
            verdicts[domain] = "clean"
    return verdicts


def _encode_bounded_log_line(line: str, max_line_bytes: int) -> bytes:
    """Encode one redacted log line as UTF-8, truncating safely to `max_line_bytes`."""
    raw = (line + "\n").encode("utf-8")
    if len(raw) <= max_line_bytes:
        return raw
    suffix = b"...[truncated]\n"
    if max_line_bytes <= len(suffix) + 1:
        budget = max(0, max_line_bytes - 1)
        prefix = line.encode("utf-8")[:budget].decode("utf-8", errors="ignore").encode("utf-8")
        return prefix + b"\n"
    budget = max_line_bytes - len(suffix)
    prefix = line.encode("utf-8")[:budget].decode("utf-8", errors="ignore").encode("utf-8")
    return prefix + suffix


def _open_drain_file_nofollow(path: Path, *, truncate: bool = True) -> int:
    """Open a bounded drain segment file with `0o600` permissions, refusing symlinks."""
    if path.is_symlink():
        raise FaultsError(f"logcat drain output file must not be a symlink: {path.name}")
    flags = os.O_WRONLY | os.O_CREAT | _NOFOLLOW | (os.O_TRUNC if truncate else os.O_APPEND)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise FaultsError(f"logcat drain output file must not be a symlink: {path.name}") from None
        raise
    os.fchmod(fd, 0o600)
    return fd


def _resolve_lease_binding(
    lease: Mapping[str, Any] | None,
    lock_dir: str | Path | None,
    lease_device: str | None,
    lease_generation: int | None,
    lease_owner: str | None,
) -> tuple[Path | None, str | None, int | None, str | None]:
    """Resolve lease lock_dir, device key, generation, and owner with env fallback when `lease` is omitted."""
    l_map = dict(lease) if lease is not None else {}
    raw_dev = lease_device or l_map.get("device") or (os.environ.get(ENV_LEASE_DEVICE) if lease is None else None)
    eff_device = str(raw_dev).strip() if raw_dev is not None and str(raw_dev).strip() else None

    raw_gen = lease_generation if lease_generation is not None else l_map.get("generation")
    if raw_gen is None and lease is None:
        env_gen = (os.environ.get(ENV_LEASE_GENERATION) or "").strip()
        if env_gen:
            try:
                raw_gen = int(env_gen)
            except ValueError:
                raw_gen = None
    eff_generation: int | None = None
    if raw_gen is not None and not isinstance(raw_gen, bool):
        try:
            eff_generation = int(raw_gen)
        except (TypeError, ValueError):
            eff_generation = None

    raw_owner = lease_owner or l_map.get("owner") or (os.environ.get(ENV_LEASE_OWNER) if lease is None else None)
    eff_owner = str(raw_owner).strip() if raw_owner is not None and str(raw_owner).strip() else None

    raw_lock_dir = lock_dir if lock_dir is not None else l_map.get("lock_dir")
    eff_lock_dir: Path | None = None
    if raw_lock_dir is not None and str(raw_lock_dir).strip():
        eff_lock_dir = resolve_lock_dir(raw_lock_dir)
    elif eff_device and eff_generation is not None:
        eff_lock_dir = resolve_lock_dir(None)
    elif os.environ.get("PHONELAB_LOCK_DIR"):
        eff_lock_dir = resolve_lock_dir(None)
    return eff_lock_dir, eff_device, eff_generation, eff_owner


class LogcatDrain:
    """Lease-scoped incremental logcat collector with bounded rotating storage and online fault matching."""

    def __init__(
        self,
        adb: Any,
        buffers: str = LOGCAT_FAULT_BUFFERS,
        out_dir: str | Path | None = None,
        max_bytes: int = 8 * 1024 * 1024,
        max_segments: int = 2,
        signatures: Sequence[str | Path | dict[str, Any]] | None = None,
        lease: Mapping[str, Any] | None = None,
        lock_dir: str | Path | None = None,
        lease_device: str | None = None,
        lease_generation: int | None = None,
        lease_owner: str | None = None,
        use_sync_markers: bool = True,
        start_timeout_s: float = 10.0,
        flush_timeout_s: float = 10.0,
        stop_grace_s: float = 2.0,
        lease_check_interval_s: float = 2.0,
        popen_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.adb = adb
        self.buffers = str(buffers or LOGCAT_FAULT_BUFFERS)
        self._out_dir_arg = Path(out_dir).expanduser() if out_dir is not None else None
        if self._out_dir_arg is not None and self._out_dir_arg.is_symlink():
            raise FaultsError(f"logcat drain out_dir must not be a symlink: {self._out_dir_arg}")
        self._owns_out_dir = out_dir is None
        self._out_dir: Path | None = self._out_dir_arg

        self._max_bytes = max(512, int(max_bytes))
        self._max_segments = max(1, int(max_segments))
        self._seg_cap = min(self._max_bytes, max(256, self._max_bytes // self._max_segments))

        self._sig_tables = load_signature_tables(signatures)
        self._logcat_sig_rules: list[dict[str, Any]] = [
            rule
            for table in self._sig_tables
            for rule in table["rules"]
            if _canonical_source_for_rule(rule["source"]) == "logcat"
        ]
        self._sig_matches_by_rule: list[deque[dict[str, Any]]] = [
            deque(maxlen=_MAX_MATCHED_LINES) for _ in self._logcat_sig_rules
        ]

        (
            self._lease_lock_dir,
            self._lease_device,
            self._lease_generation,
            self._lease_owner,
        ) = _resolve_lease_binding(lease, lock_dir, lease_device, lease_generation, lease_owner)

        self.use_sync_markers = bool(use_sync_markers)
        self.start_timeout_s = max(0.05, float(start_timeout_s))
        self.flush_timeout_s = max(0.05, float(flush_timeout_s))
        self.stop_grace_s = max(0.05, float(stop_grace_s))
        self.lease_check_interval_s = max(0.02, float(lease_check_interval_s))
        self._popen_factory = popen_factory

        self.drain_id = secrets.token_hex(8)
        self._start_marker_re = re.compile(rf"phonelab\.drain.*START:{re.escape(self.drain_id)}(?:\s|$)")
        self._end_marker_re = re.compile(rf"phonelab\.drain.*END:{re.escape(self.drain_id)}(?:\s|$)")

        self._lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._start_marker_event = threading.Event()
        self._end_marker_event = threading.Event()

        self._proc: Any = None
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._atexit_registered = False

        self._started = False
        self._stopped = False
        self._active_fd: int | None = None
        self._segment_sizes: list[int] = [0] * self._max_segments

        self._start_device_time_s: float | None = None
        self._end_device_time_s: float | None = None
        self._buffers: dict[str, float] = {}
        self._pending_buffer: str | None = "unknown"
        self._seen_buffer_headers: set[str] = set()

        self._lines_scanned = 0
        self._lines_dropped = 0
        self._env_lines_excluded = 0
        self._bytes_written = 0
        self._bytes_retained = 0
        self._rotations = 0

        self._gap_detected = False
        self._gap_reason: str | None = None
        self._teardown_quiesced = False
        self._sync_markers_available = False

        self._counts: dict[str, int] = {name: 0 for name, _ in _LOGCAT_PATTERNS}
        self._matches: deque[dict[str, str]] = deque(maxlen=_MAX_MATCHED_LINES)
        self._lines: deque[str] = deque(maxlen=_MAX_LOGCAT_LINES)

    @property
    def out_dir(self) -> Path | None:
        return self._out_dir

    def __enter__(self) -> "LogcatDrain":
        if not self._started and not self._stopped:
            self.start()
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> bool:
        self.stop()
        return False

    def close(self) -> None:
        """Alias for `stop()`."""
        self.stop()

    def _segment_paths(self) -> list[Path]:
        assert self._out_dir is not None
        paths = [self._out_dir / "logcat-drain.log"]
        for idx in range(1, self._max_segments):
            paths.append(self._out_dir / f"logcat-drain.{idx}.log")
        return paths

    def _prepare_storage(self) -> None:
        if self._out_dir_arg is not None:
            if self._out_dir_arg.is_symlink():
                raise FaultsError(f"logcat drain out_dir must not be a symlink: {self._out_dir_arg}")
            self._out_dir_arg.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self._out_dir_arg.is_symlink():
                raise FaultsError(f"logcat drain out_dir must not be a symlink: {self._out_dir_arg}")
            self._out_dir = self._out_dir_arg
        else:
            tmp_dir = Path(tempfile.mkdtemp(prefix="phonelab-logcat-drain-"))
            os.chmod(tmp_dir, 0o700)
            self._out_dir = tmp_dir

        seg_paths = self._segment_paths()
        for p in seg_paths:
            if p.is_symlink():
                raise FaultsError(f"logcat drain output file must not be a symlink: {p.name}")
            if p.exists():
                p.unlink()
        self._segment_sizes = [0] * self._max_segments
        self._active_fd = _open_drain_file_nofollow(seg_paths[0], truncate=True)

    def _close_active_fd_locked(self) -> None:
        if self._active_fd is not None:
            try:
                os.close(self._active_fd)
            except OSError:
                pass
            self._active_fd = None

    def _rotate_segments_locked(self) -> None:
        seg_paths = self._segment_paths()
        self._close_active_fd_locked()
        if self._max_segments == 1:
            self._segment_sizes[0] = 0
            self._active_fd = _open_drain_file_nofollow(seg_paths[0], truncate=True)
            self._rotations += 1
            return

        oldest = seg_paths[-1]
        if oldest.is_symlink():
            raise FaultsError(f"logcat drain output file must not be a symlink: {oldest.name}")
        if oldest.exists():
            oldest.unlink()
        self._segment_sizes[-1] = 0

        for idx in range(self._max_segments - 2, -1, -1):
            src = seg_paths[idx]
            dst = seg_paths[idx + 1]
            if dst.is_symlink():
                raise FaultsError(f"logcat drain output file must not be a symlink: {dst.name}")
            if src.exists():
                if src.is_symlink():
                    raise FaultsError(f"logcat drain output file must not be a symlink: {src.name}")
                os.replace(src, dst)
                self._segment_sizes[idx + 1] = self._segment_sizes[idx]
                self._segment_sizes[idx] = 0

        self._active_fd = _open_drain_file_nofollow(seg_paths[0], truncate=True)
        self._rotations += 1

    def _write_segment_line_locked(self, redacted: str) -> None:
        if self._active_fd is None or self._out_dir is None:
            return
        max_line = min(self._seg_cap, self._max_bytes)
        encoded = _encode_bounded_log_line(redacted, max_line)
        if self._segment_sizes[0] + len(encoded) > self._seg_cap:
            self._rotate_segments_locked()

        seg_paths = self._segment_paths()
        while sum(self._segment_sizes) + len(encoded) > self._max_bytes:
            pruned = False
            for idx in range(self._max_segments - 1, 0, -1):
                if self._segment_sizes[idx] > 0:
                    p = seg_paths[idx]
                    if p.is_symlink():
                        raise FaultsError(f"logcat drain output file must not be a symlink: {p.name}")
                    if p.exists():
                        p.unlink()
                    self._segment_sizes[idx] = 0
                    pruned = True
                    break
            if not pruned:
                if self._segment_sizes[0] == 0:
                    break
                self._rotate_segments_locked()

        view = memoryview(encoded)
        offset = 0
        while offset < len(encoded):
            written = os.write(self._active_fd, view[offset:])
            if written <= 0:
                raise OSError("short write on logcat drain segment")
            offset += written
            self._segment_sizes[0] += written
            self._bytes_written += written
            self._bytes_retained = sum(self._segment_sizes)

    def _set_gap(self, reason: str, *, override: bool = False) -> None:
        with self._lock:
            self._gap_detected = True
            if override or self._gap_reason is None:
                self._gap_reason = reason

    def inject_gap(self, reason: str = "injected_gap") -> None:
        """Explicitly mark a capture continuity gap for fail-closed validation and testing."""
        self._set_gap(str(reason or "injected_gap"), override=True)

    def _handle_stdout_line(self, text_line: str) -> None:
        line = text_line.strip()
        if not line:
            return
        if self._start_marker_re.search(line):
            self._start_marker_event.set()
            return
        if self._end_marker_re.search(line):
            self._end_marker_event.set()
            return

        m_buf = _LOGCAT_BUFFER_RE.match(line)
        if m_buf:
            buf_name = m_buf.group(1)
            with self._lock:
                if buf_name in self._seen_buffer_headers:
                    self._gap_detected = True
                    if self._gap_reason is None:
                        self._gap_reason = "stream_restarted"
                self._seen_buffer_headers.add(buf_name)
                self._pending_buffer = buf_name
            return

        overflow = bool(_LOGCAT_OVERFLOW_RE.search(line))
        ts = _logcat_ts(line)
        if is_env_dump_line(line):
            with self._lock:
                if self._pending_buffer is not None and ts is not None:
                    self._buffers.setdefault(self._pending_buffer, ts)
                    self._pending_buffer = None
                self._env_lines_excluded += 1
                if overflow:
                    self._gap_detected = True
                    if self._gap_reason is None:
                        self._gap_reason = "stream_overflow"
            return

        redacted = redact_text(line, self.adb)
        low = line.lower()
        gpu_line = any(word in low for word in _GPU_DRIVER_WORDS)
        matched_cats: list[str] = []
        for cat, pat in _LOGCAT_PATTERNS:
            if (gpu_line or cat != "gpu_driver_error") and pat.search(line):
                matched_cats.append(cat)

        sig_hits: list[tuple[int, dict[str, Any]]] = []
        for idx, rule in enumerate(self._logcat_sig_rules):
            if rule["compiled"].search(redacted):
                sig_hits.append(
                    (
                        idx,
                        {
                            "id": rule["id"],
                            "domain": rule["domain"],
                            "severity": rule["severity"],
                            "source": "logcat",
                            "seq": None,
                            "timestamp_s": ts,
                            "line": redacted,
                            "table_sha256": rule["table_sha256"],
                        },
                    )
                )

        with self._lock:
            if self._pending_buffer is not None and ts is not None:
                self._buffers.setdefault(self._pending_buffer, ts)
                self._pending_buffer = None
            if overflow:
                self._gap_detected = True
                if self._gap_reason is None:
                    self._gap_reason = "stream_overflow"
            self._lines_scanned += 1
            try:
                self._write_segment_line_locked(redacted)
            except (FaultsError, OSError):
                self._close_active_fd_locked()
                self._gap_detected = True
                if self._gap_reason is None:
                    self._gap_reason = "storage_error"

            if self._lines.maxlen is not None and len(self._lines) >= self._lines.maxlen:
                self._lines_dropped += 1
            self._lines.append(redacted)

            for cat in matched_cats:
                self._counts[cat] += 1
            if matched_cats:
                self._matches.append({"category": matched_cats[0], "line": redacted})
            for idx, hit in sig_hits:
                self._sig_matches_by_rule[idx].append(hit)

    def _stdout_loop(self, stream: Any) -> None:
        if stream is None:
            return
        while True:
            try:
                raw_line = stream.readline()
            except (OSError, ValueError):
                break
            if not raw_line:
                break
            if isinstance(raw_line, str):
                text_line = raw_line
            else:
                text_line = raw_line.decode("utf-8", errors="replace")
            self._handle_stdout_line(text_line)
        if not self._stop_event.is_set():
            self._set_gap("stream_interrupted")

    def _stderr_loop(self, stream: Any) -> None:
        if stream is None:
            return
        while True:
            try:
                raw_line = stream.readline()
            except (OSError, ValueError):
                break
            if not raw_line:
                break
            if isinstance(raw_line, str):
                text_line = raw_line
            else:
                text_line = raw_line.decode("utf-8", errors="replace")
            if _STDERR_EOF_RE.search(text_line):
                self._set_gap("stream_eof")

    def _check_lease_valid(self) -> bool:
        if not (self._lease_lock_dir and self._lease_device and self._lease_generation is not None):
            return True
        meta_path = self._lease_lock_dir / f"{_sanitize_key(self._lease_device)}.json"
        try:
            data = _read_json_nofollow(meta_path)
        except (LockError, OSError):
            return False
        if data is None:
            return False
        cur_gen = data.get("generation")
        return not isinstance(cur_gen, bool) and cur_gen == self._lease_generation

    def _terminate_collector(self) -> bool:
        with self._proc_lock:
            proc = self._proc
            if proc is None:
                return True
            pgid = int(getattr(proc, "pid", 0) or 0)
            quiesced = _terminate_and_confirm_quiescence(proc, pgid, grace_s=self.stop_grace_s)
            pgid_alive = _pgid_is_alive(pgid) if pgid > 1 else False
            return bool(quiesced and not pgid_alive)

    def _watchdog_loop(self) -> None:
        while not self._stop_event.is_set():
            if not self._check_lease_valid():
                self._set_gap("lease_lost")
                self._terminate_collector()
                break
            if self._stop_event.wait(self.lease_check_interval_s):
                break

    def _cleanup_private_out_dir(self) -> None:
        if self._owns_out_dir and self._out_dir is not None:
            shutil.rmtree(self._out_dir, ignore_errors=True)

    def _atexit_stop(self) -> None:
        try:
            self.stop()
        except Exception:
            pass

    def _atexit_unregister(self) -> None:
        if self._atexit_registered:
            try:
                atexit.unregister(self._atexit_stop)
            except Exception:
                pass
            self._atexit_registered = False

    def start(self) -> "LogcatDrain":
        """Start the incremental logcat collector process and reader/watchdog threads."""
        if self._stopped:
            raise FaultsError("LogcatDrain cannot be restarted after stop()")
        if self._started:
            return self

        self._prepare_storage()
        try:
            raw_ts = _safe_shell(self.adb, "date", "+%s").strip()
            self._start_device_time_s = float(raw_ts) if raw_ts.isdigit() else None

            prefix = list(self.adb._prefix()) if hasattr(self.adb, "_prefix") else ["adb"]
            cmd = prefix + ["logcat", "-b", self.buffers, "-v", "threadtime", "-v", "year", "-v", "zone"]
            popen = self._popen_factory or subprocess.Popen
            self._proc = popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except Exception:
            with self._lock:
                self._close_active_fd_locked()
            self._cleanup_private_out_dir()
            raise

        self._started = True
        atexit.register(self._atexit_stop)
        self._atexit_registered = True

        self._stdout_thread = threading.Thread(
            target=self._stdout_loop,
            args=(getattr(self._proc, "stdout", None),),
            name=f"phonelab-drain-out-{self.drain_id[:6]}",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._stderr_loop,
            args=(getattr(self._proc, "stderr", None),),
            name=f"phonelab-drain-err-{self.drain_id[:6]}",
            daemon=True,
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

        if self._lease_lock_dir and self._lease_device and self._lease_generation is not None:
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop,
                name=f"phonelab-drain-wd-{self.drain_id[:6]}",
                daemon=True,
            )
            self._watchdog_thread.start()

        if self.use_sync_markers:
            try:
                self.adb.shell("log", "-t", "phonelab.drain", f"START:{self.drain_id}", timeout=5)
                self._sync_markers_available = True
            except Exception:
                self._sync_markers_available = False
            if self._sync_markers_available:
                if not self._start_marker_event.wait(timeout=self.start_timeout_s):
                    self._set_gap("start_marker_missing")

        return self

    def stop(self) -> None:
        """Stop the collector process group cleanly, flush sync markers, and verify quiescence."""
        with self._stop_lock:
            if self._stopped:
                return
            self._atexit_unregister()
            if not self._started:
                self._stopped = True
                with self._lock:
                    self._close_active_fd_locked()
                self._cleanup_private_out_dir()
                return

            self._stop_event.set()
            with self._lock:
                lease_was_lost = self._gap_reason == "lease_lost"
            proc = self._proc
            already_exited = proc is not None and proc.poll() is not None
            if already_exited:
                self._set_gap("stream_interrupted")
            elif not lease_was_lost and proc is not None and self._sync_markers_available:
                try:
                    self.adb.shell("log", "-t", "phonelab.drain", f"END:{self.drain_id}", timeout=5)
                    end_log_ok = True
                except Exception:
                    end_log_ok = False
                    self._sync_markers_available = False
                    self._set_gap("flush_marker_missing")
                if end_log_ok and not self._end_marker_event.wait(timeout=self.flush_timeout_s):
                    self._set_gap("flush_marker_missing")

            if lease_was_lost:
                end_ts: float | None = None
            else:
                raw_end = _safe_shell(self.adb, "date", "+%s").strip()
                end_ts = float(raw_end) if raw_end.isdigit() else None

            quiesced = self._terminate_collector()
            for th in (self._watchdog_thread, self._stdout_thread, self._stderr_thread):
                if th is not None and th.is_alive():
                    th.join(timeout=1.0)

            if proc is not None:
                for stream_name in ("stdout", "stderr", "stdin"):
                    stream = getattr(proc, stream_name, None)
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass

            for th in (self._stdout_thread, self._stderr_thread):
                if th is not None and th.is_alive():
                    th.join(timeout=0.5)

            pgid = int(getattr(proc, "pid", 0) or 0) if proc is not None else 0
            pgid_alive = _pgid_is_alive(pgid) if pgid > 1 else False
            final_quiesced = bool(quiesced and not pgid_alive)

            with self._lock:
                self._teardown_quiesced = final_quiesced
                if end_ts is None:
                    end_ts = next((t for ln in reversed(self._lines) if (t := _logcat_ts(ln)) is not None), None)
                self._end_device_time_s = end_ts
                if (
                    self._start_device_time_s is not None
                    and end_ts is not None
                    and end_ts < self._start_device_time_s
                ):
                    self._gap_detected = True
                    if self._gap_reason is None:
                        self._gap_reason = "clock_regression"
                self._close_active_fd_locked()
            self._cleanup_private_out_dir()
            self._stopped = True

    def signature_tables_metadata(self) -> list[dict[str, Any]]:
        """Return deduplicated metadata for signature tables compiled on this drain."""
        return _signature_tables_metadata(self._sig_tables)

    def signature_matches(self) -> list[dict[str, Any]]:
        """Return online-evaluated logcat signature matches retained across rotations."""
        with self._lock:
            out: list[dict[str, Any]] = []
            for bucket in self._sig_matches_by_rule:
                out.extend(bucket)
            return out

    def snapshot_section(self) -> dict[str, Any]:
        """Return a `capture_fault_snapshot`-compatible `logcat` section."""
        with self._lock:
            readable = bool(self._started)
            gap_detected = bool(self._gap_detected)
            teardown_quiesced = bool(self._teardown_quiesced)
            continuity_ok = bool(readable and not gap_detected and (not self._stopped or teardown_quiesced))
            sync_verified = bool(
                self._sync_markers_available
                and self._start_marker_event.is_set()
                and self._end_marker_event.is_set()
            )
            device_time_s = self._end_device_time_s
            if device_time_s is None:
                device_time_s = next((t for ln in reversed(self._lines) if (t := _logcat_ts(ln)) is not None), None)
            if (
                self._start_device_time_s is not None
                and device_time_s is not None
                and device_time_s < self._start_device_time_s
            ):
                continuity_ok = False
            counts = dict(self._counts)
            return {
                "readable": readable,
                "mode": "incremental_drain",
                "drain_id": self.drain_id,
                "lease_generation": self._lease_generation,
                "lease_owner": redact_text(self._lease_owner, self.adb) if self._lease_owner else None,
                "lines_scanned": self._lines_scanned,
                "lines_retained": len(self._lines),
                "lines_dropped": self._lines_dropped,
                "env_lines_excluded": self._env_lines_excluded,
                "bytes_written": self._bytes_written,
                "bytes_retained": self._bytes_retained,
                "max_bytes": self._max_bytes,
                "rotations": self._rotations,
                "buffers": dict(self._buffers),
                "device_time_s": device_time_s,
                "start_device_time_s": self._start_device_time_s,
                "continuity_ok": continuity_ok,
                "gap_detected": gap_detected,
                "gap_reason": self._gap_reason,
                "teardown_quiesced": teardown_quiesced,
                "sync_markers_verified": sync_verified,
                "total_matches": sum(counts.values()),
                "counts": counts,
                "matches": list(self._matches),
                "lines": list(self._lines),
            }


@contextmanager
def lease_logcat_drain(
    adb: Any,
    buffers: str = LOGCAT_FAULT_BUFFERS,
    out_dir: str | Path | None = None,
    max_bytes: int = 8 * 1024 * 1024,
    max_segments: int = 2,
    signatures: Sequence[str | Path | dict[str, Any]] | None = None,
    lease: Mapping[str, Any] | None = None,
    lock_dir: str | Path | None = None,
    lease_device: str | None = None,
    lease_generation: int | None = None,
    lease_owner: str | None = None,
    use_sync_markers: bool = True,
    start_timeout_s: float = 3.0,
    flush_timeout_s: float = 3.0,
    stop_grace_s: float = 2.0,
    lease_check_interval_s: float = 2.0,
    popen_factory: Callable[..., Any] | None = None,
) -> Iterator[LogcatDrain]:
    """Context manager that starts a `LogcatDrain` and guarantees process-group teardown on exit."""
    drain = LogcatDrain(
        adb,
        buffers=buffers,
        out_dir=out_dir,
        max_bytes=max_bytes,
        max_segments=max_segments,
        signatures=signatures,
        lease=lease,
        lock_dir=lock_dir,
        lease_device=lease_device,
        lease_generation=lease_generation,
        lease_owner=lease_owner,
        use_sync_markers=use_sync_markers,
        start_timeout_s=start_timeout_s,
        flush_timeout_s=flush_timeout_s,
        stop_grace_s=stop_grace_s,
        lease_check_interval_s=lease_check_interval_s,
        popen_factory=popen_factory,
    )
    drain.start()
    try:
        yield drain
    finally:
        drain.stop()


def capture_fault_snapshot(
    adb: Any,
    *,
    logcat_lines: int | None = 400,
    cursor_path: str | Path | None = None,
    signatures: Sequence[str | Path | dict[str, Any]] | None = None,
    logcat_drain: LogcatDrain | None = None,
) -> dict:
    """Capture a fault snapshot across logcat, dropbox, kernel ring buffer, PVR, and external signatures.

    Pass `logcat_lines=None` for snapshots that will be diffed: it reads every retained logcat line. A
    tail that does not reach back to the "before" snapshot diffs as `GAP_DETECTED`, never `CLEAN`.
    """
    sig_tables = load_signature_tables(signatures)
    captured_at = time.time()

    # 1. Logcat. Read the device clock first so nothing logged during the dump falls between snapshots.
    drain_sig_meta: list[dict[str, Any]] = []
    drain_sig_matches: list[dict[str, Any]] = []
    drain_sig_shas: set[str] = set()
    if logcat_drain is not None:
        logcat_drain.stop()
        logcat_info = logcat_drain.snapshot_section()
        drain_sig_meta = logcat_drain.signature_tables_metadata()
        drain_sig_matches = logcat_drain.signature_matches()
        drain_sig_shas = {str(m["sha256"]) for m in drain_sig_meta if isinstance(m, dict) and m.get("sha256")}
    else:
        device_clock = _safe_shell(adb, "date", "+%s").strip()
        lc_cmd = ["logcat", "-d", "-b", LOGCAT_FAULT_BUFFERS, "-v", "threadtime", "-v", "year", "-v", "zone"]
        if logcat_lines is not None:
            lc_cmd += ["-t", str(int(logcat_lines))]
        try:
            lc_raw = adb.shell(*lc_cmd, timeout=_FULL_LOGCAT_TIMEOUT_S if logcat_lines is None else 15)
            logcat_info = parse_logcat_faults(lc_raw, adb=adb)
            logcat_info["tail_lines"] = logcat_lines
            logcat_info["device_time_s"] = (
                float(device_clock)
                if device_clock.isdigit()
                else next((t for ln in reversed(logcat_info["lines"]) if (t := _logcat_ts(ln)) is not None), None)
            )
        except Exception as exc:
            logcat_info = {
                "readable": False,
                "error": redact_text(str(exc), adb),
                "lines_scanned": 0,
                "total_matches": 0,
                "counts": {name: 0 for name, _ in _LOGCAT_PATTERNS},
                "matches": [],
                "lines": [],
            }

    # 2. Dropbox
    try:
        db_raw = adb.shell("dumpsys", "dropbox")
        dropbox_info = parse_dropbox(db_raw, adb=adb)
    except Exception as exc:
        dropbox_info = {
            "readable": False,
            "error": redact_text(str(exc), adb),
            "total_entries": 0,
            "counts": {"anr": 0, "native_crash": 0, "tombstone": 0, "crash": 0},
            "entries": [],
        }

    # 3. Boot ID + /dev/kmsg or dmesg
    boot_id_raw = _safe_shell(adb, "cat", "/proc/sys/kernel/random/boot_id").strip()
    boot_id = redact_text(boot_id_raw, adb) if boot_id_raw and "permission denied" not in boot_id_raw.lower() else None

    kmsg_raw = _safe_shell(adb, "timeout 1 cat /dev/kmsg 2>/dev/null; true")
    kernel_info = parse_kmsg(kmsg_raw, adb=adb) if kmsg_raw.strip() else {"readable": False}
    if not kernel_info.get("readable"):
        dmesg_raw = _safe_shell(adb, "dmesg")
        kernel_info = (
            parse_dmesg(dmesg_raw, adb=adb)
            if dmesg_raw.strip()
            else {
                "readable": False,
                "source": "none",
                "min_seq": None,
                "max_seq": None,
                "min_ts_s": None,
                "max_ts_s": None,
                "counts": {name: 0 for name, _ in _KERNEL_PATTERNS},
                "events": [],
                "records": [],
            }
        )

    kernel_readable = bool(kernel_info.get("readable"))
    boot_reset = False
    wrap_detected = False
    gap_detected = False
    discontinuity_reason: str | None = None if kernel_readable else "unavailable"
    events_since_cursor = list(kernel_info.get("events", []))

    if kernel_readable:
        if kernel_info.get("seq_regression") or kernel_info.get("clock_regression"):
            boot_reset = True
            gap_detected = True
            discontinuity_reason = "reboot"
        elif kernel_info.get("internal_seq_gaps") or kernel_info.get("internal_gap_detected"):
            gap_detected = True
            discontinuity_reason = "gap"

    if cursor_path is not None and kernel_readable:
        cpath = Path(cursor_path)
        prev = _read_cursor(cpath)
        if prev is not None:
            prev_boot = prev.get("boot_id")
            prev_seq = prev.get("last_seq")
            prev_min_seq = prev.get("min_seq")
            prev_ts = prev.get("last_ts_s")
            prev_min_ts = prev.get("min_ts_s")
            prev_anchor = prev.get("tail_anchor")
            cur_min_seq = kernel_info.get("min_seq")
            cur_max_seq = kernel_info.get("max_seq")
            cur_min_ts = kernel_info.get("min_ts_s")
            cur_max_ts = kernel_info.get("max_ts_s")

            if (
                (prev_boot and boot_id and prev_boot != boot_id)
                or (isinstance(prev_seq, int) and isinstance(cur_max_seq, int) and cur_max_seq < prev_seq)
                or (
                    prev_seq is None
                    and isinstance(prev_ts, (int, float))
                    and isinstance(cur_max_ts, (int, float))
                    and float(cur_max_ts) + 1e-3 < float(prev_ts)
                )
            ):
                boot_reset = True
                gap_detected = True
                discontinuity_reason = "reboot"
            elif isinstance(prev_seq, int) and isinstance(cur_min_seq, int):
                if cur_min_seq > prev_seq + 1 and (prev_min_seq is None or cur_min_seq > int(prev_min_seq)):
                    wrap_detected = True
                    gap_detected = True
                    discontinuity_reason = "wrap"
                elif cur_min_seq > prev_seq + 1:
                    gap_detected = True
                    discontinuity_reason = "gap"
                else:
                    post_gaps = [
                        g for g in (kernel_info.get("internal_seq_gaps") or []) if len(g) == 2 and g[1] > prev_seq
                    ]
                    if post_gaps:
                        gap_detected = True
                        discontinuity_reason = "gap"
                events_since_cursor = [
                    ev
                    for ev in kernel_info.get("events", [])
                    if isinstance(ev.get("seq"), int) and ev["seq"] > prev_seq
                ]
            elif kernel_info.get("source") == "dmesg":
                recs = kernel_info.get("records") or []
                if isinstance(prev_ts, (int, float)) and isinstance(cur_min_ts, (int, float)) and float(cur_min_ts) > float(prev_ts):
                    wrap_detected = True
                    gap_detected = True
                    discontinuity_reason = "wrap"
                elif prev_anchor and recs and not _anchor_present_in_records(prev_anchor, recs):
                    if isinstance(prev_min_ts, (int, float)) and isinstance(cur_min_ts, (int, float)) and float(cur_min_ts) > float(prev_min_ts):
                        wrap_detected = True
                        gap_detected = True
                        discontinuity_reason = "wrap"
                    else:
                        gap_detected = True
                        discontinuity_reason = "gap"

        _write_cursor(
            cpath,
            {
                "boot_id": boot_id,
                "source": kernel_info.get("source"),
                "min_seq": kernel_info.get("min_seq"),
                "last_seq": kernel_info.get("max_seq"),
                "min_ts_s": kernel_info.get("min_ts_s"),
                "last_ts_s": kernel_info.get("max_ts_s"),
                "tail_anchor": kernel_info.get("tail_anchor"),
                "updated_at": captured_at,
            },
        )

    continuity_ok = bool(kernel_readable and discontinuity_reason is None)
    kernel_info["boot_id"] = boot_id
    kernel_info["boot_reset"] = boot_reset
    kernel_info["wrap_detected"] = wrap_detected
    kernel_info["gap_detected"] = gap_detected
    kernel_info["discontinuity_reason"] = discontinuity_reason
    kernel_info["events_since_cursor"] = events_since_cursor

    # 4. /proc/pvr/gpu00/debug_dump
    pvr_raw = _safe_shell(adb, "cat", "/proc/pvr/gpu00/debug_dump")
    pvr_info = parse_pvr_debug_dump(pvr_raw, adb=adb)

    snap_base: dict[str, Any] = {
        "captured_at": captured_at,
        "boot_id": boot_id,
        "logcat": logcat_info,
        "dropbox": dropbox_info,
        "kernel": kernel_info,
        "pvr": pvr_info,
    }
    if logcat_drain is not None:
        eval_tables: list[dict[str, Any]] = []
        for table in sig_tables:
            if table["sha256"] in drain_sig_shas:
                non_lc_rules = [r for r in table["rules"] if _canonical_source_for_rule(r["source"]) != "logcat"]
                if non_lc_rules:
                    eval_tables.append({**table, "rules": non_lc_rules})
            else:
                eval_tables.append(table)
        sig_matches = drain_sig_matches + _evaluate_signatures_on_snapshot(snap_base, eval_tables, adb=adb)
        all_sig_meta: list[dict[str, Any]] = list(drain_sig_meta)
        seen_meta_shas = set(drain_sig_shas)
        for meta in _signature_tables_metadata(sig_tables):
            if meta["sha256"] not in seen_meta_shas:
                seen_meta_shas.add(meta["sha256"])
                all_sig_meta.append(meta)
        prior_dropped = int(logcat_info.get("lines_dropped", 0))
        extra_dropped = max(0, len(logcat_info["lines"]) - _MAX_LOGCAT_LINES)
        logcat_info["lines_dropped"] = prior_dropped + extra_dropped
        logcat_info["lines"] = logcat_info["lines"][-_MAX_LOGCAT_LINES:]
    else:
        sig_matches = _evaluate_signatures_on_snapshot(snap_base, sig_tables, adb=adb)
        all_sig_meta = _signature_tables_metadata(sig_tables)
        # Bound storage only after every supplied signature has seen the whole window.
        logcat_info["lines_dropped"] = max(0, len(logcat_info["lines"]) - _MAX_LOGCAT_LINES)
        logcat_info["lines"] = logcat_info["lines"][-_MAX_LOGCAT_LINES:]
    sig_by_source: set[str] = {m["source"] for m in sig_matches}
    sig_by_domain: set[str] = {m["domain"] for m in sig_matches}

    # 3-state per-source verdicts ("clean" / "fault" / "unavailable")
    if not logcat_info.get("readable"):
        lc_verdict = "unavailable"
    elif (logcat_info.get("total_matches") or 0) > 0 or "logcat" in sig_by_source:
        lc_verdict = "fault"
    else:
        lc_verdict = "clean"

    db_counts = dropbox_info.get("counts") or {}
    if not dropbox_info.get("readable"):
        db_verdict = "unavailable"
    elif sum(int(v) for v in db_counts.values()) > 0 or "dropbox" in sig_by_source:
        db_verdict = "fault"
    else:
        db_verdict = "clean"

    if not kernel_readable:
        k_verdict = "unavailable"
    elif len(events_since_cursor) > 0 or "kernel" in sig_by_source:
        k_verdict = "fault"
    elif not continuity_ok:
        k_verdict = "unavailable"
    else:
        k_verdict = "clean"

    if not pvr_info.get("readable"):
        pvr_verdict = "unavailable"
    elif (
        (pvr_info.get("hwr_count") or 0) > 0
        or (pvr_info.get("recovery_count") or 0) > 0
        or bool(pvr_info.get("lockup_detected"))
        or "pvr" in sig_by_source
    ):
        pvr_verdict = "fault"
    else:
        pvr_verdict = "clean"

    source_verdicts: dict[str, str] = {
        "kernel": k_verdict,
        "logcat": lc_verdict,
        "dropbox": db_verdict,
        "pvr": pvr_verdict,
    }
    if logcat_drain is not None:
        all_eval_tables: list[dict[str, Any]] = []
        seen_eval_shas: set[str] = set()
        for t in list(logcat_drain._sig_tables) + list(sig_tables):
            if t["sha256"] not in seen_eval_shas:
                seen_eval_shas.add(t["sha256"])
                all_eval_tables.append(t)
        domain_verdicts = _compute_domain_verdicts(all_eval_tables, source_verdicts, sig_by_domain)
    else:
        domain_verdicts = _compute_domain_verdicts(sig_tables, source_verdicts, sig_by_domain)
    for dom, dom_verdict in domain_verdicts.items():
        if dom not in source_verdicts:
            source_verdicts[dom] = dom_verdict

    snap = {
        **snap_base,
        "source_verdicts": source_verdicts,
        "domain_verdicts": domain_verdicts,
        "continuity": {
            "source": kernel_info.get("source"),
            "readable": kernel_readable,
            "continuity_ok": continuity_ok,
            "discontinuity_reason": discontinuity_reason,
            "wrap_detected": wrap_detected,
            "gap_detected": gap_detected,
            "reboot_detected": boot_reset,
            "boot_id": boot_id,
            "min_seq": kernel_info.get("min_seq"),
            "max_seq": kernel_info.get("max_seq"),
            "min_ts_s": kernel_info.get("min_ts_s"),
            "max_ts_s": kernel_info.get("max_ts_s"),
        },
        "signature_tables": all_sig_meta,
        "signature_matches": sig_matches,
    }
    # Log lines were redacted while parsing; a second pass over the whole buffer would only cost time.
    stored_lines = logcat_info.pop("lines")
    clean = redact_obj(snap, adb)
    clean["logcat"]["lines"] = stored_lines
    return clean


def _counter_diff_items(before_items: list[Any], after_items: list[Any]) -> list[Any]:
    c_before = Counter(before_items)
    c_after = Counter(after_items)
    diff = c_after - c_before
    out: list[Any] = []
    for key, count in diff.items():
        out.extend([key] * count)
    return out


def _logcat_since(before: dict[str, Any]) -> float | None:
    """Device time of the "before" snapshot (host time for snapshots that predate `device_time_s`)."""
    since = (before.get("logcat") or {}).get("device_time_s")
    return since if since is not None else before.get("captured_at")


def _logcat_gap_reason(
    before: dict[str, Any], after: dict[str, Any], sig_tables: Sequence[dict[str, Any]]
) -> str | None:
    """Why the "after" logcat cannot prove it covers everything since "before", or None when it can."""
    b = before.get("logcat") or {}
    a = after.get("logcat") or {}
    if not (b.get("readable", True) and a.get("readable", True)):
        return "unavailable"
    if a.get("mode") == "incremental_drain":
        if a.get("gap_detected") or a.get("gap_reason"):
            return str(a.get("gap_reason") or "drain_gap")
        if not a.get("teardown_quiesced"):
            return "collector_not_quiesced"
        if (
            a.get("start_device_time_s") is not None
            and a.get("device_time_s") is not None
            and a["device_time_s"] < a["start_device_time_s"]
        ):
            return "clock_regression"
        if a.get("continuity_ok") is False:
            return "drain_continuity_failed"
    if any(s.get("lines_scanned") and not s.get("buffers") for s in (b, a)):
        return "no_coverage_record"
    since = _logcat_since(before)
    if since is None:
        return None
    if a.get("device_time_s") is not None and a["device_time_s"] < since:
        return "clock_regression"

    b_bufs: dict[str, float] = b.get("buffers") or {}
    a_bufs: dict[str, float] = a.get("buffers") or {}
    for name, oldest in a_bufs.items():
        # Checked per buffer: an old line in a quiet buffer says nothing about a busy one. An unchanged
        # oldest line means nothing was evicted.
        if oldest > max(since, b_bufs.get(name, since)) and (name in b_bufs or name not in _QUIET_LOGCAT_BUFFERS):
            return "rolled_over"
    if a.get("tail_lines") is None and set(b_bufs) - set(a_bufs):
        return "rolled_over"

    # Tables first supplied at diff time only see the stored lines.
    if a.get("lines_dropped"):
        recorded = {m.get("sha256") for m in (after.get("signature_tables") or []) if isinstance(m, dict)}
        late = any(
            rule["source"] == "logcat" for t in sig_tables if t["sha256"] not in recorded for rule in t["rules"]
        )
        first_ts = next((t for ln in a.get("lines") or [] if (t := _logcat_ts(ln)) is not None), None)
        if late and (first_ts is None or first_ts > since):
            return "stored_lines_truncated"
    return None


def _diff_signature_matches(
    before: dict[str, Any],
    after: dict[str, Any],
    sig_tables: Sequence[dict[str, Any]],
    *,
    boot_reset: bool,
    logcat_since: float | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Combine snapshot-recorded signature matches and freshly supplied `--signatures` tables."""
    before_shas = {
        str(m["sha256"])
        for m in (before.get("signature_tables") or [])
        if isinstance(m, dict) and isinstance(m.get("sha256"), str)
    }
    after_shas = {
        str(m["sha256"])
        for m in (after.get("signature_tables") or [])
        if isinstance(m, dict) and isinstance(m.get("sha256"), str)
    }
    existing_meta: list[dict[str, Any]] = []
    seen_shas: set[str] = set()
    for snap in (before, after):
        for m in snap.get("signature_tables") or []:
            if isinstance(m, dict) and isinstance(m.get("sha256"), str) and m["sha256"] not in seen_shas:
                seen_shas.add(m["sha256"])
                existing_meta.append(m)

    b_recorded = list(before.get("signature_matches") or [])
    a_recorded = list(after.get("signature_matches") or [])

    extra_for_before = [t for t in sig_tables if t["sha256"] not in before_shas]
    extra_for_after = [t for t in sig_tables if t["sha256"] not in after_shas]
    extra_meta = [t for t in sig_tables if t["sha256"] not in seen_shas]
    all_meta = existing_meta + _signature_tables_metadata(extra_meta)

    if extra_for_before:
        b_recorded = b_recorded + _evaluate_signatures_on_snapshot(before, extra_for_before)
    if extra_for_after:
        a_recorded = a_recorded + _evaluate_signatures_on_snapshot(after, extra_for_after)
    if logcat_since is not None:
        a_recorded = [
            m
            for m in a_recorded
            if m.get("source") != "logcat" or m.get("timestamp_s") is None or m["timestamp_s"] >= logcat_since
        ]

    k_b = before.get("kernel") or {}
    k_a = after.get("kernel") or {}
    b_max_seq = k_b.get("max_seq") if (k_b.get("readable") and k_b.get("source") == "kmsg" and not boot_reset) else None

    new_matches: list[dict[str, Any]] = []
    if isinstance(b_max_seq, int) and k_a.get("source") == "kmsg":
        for m in a_recorded:
            if m.get("source") == "kernel" and isinstance(m.get("seq"), int):
                if m["seq"] > b_max_seq:
                    new_matches.append(m)

    def _non_seq_key(m: dict[str, Any]) -> tuple[Any, ...]:
        return (
            m.get("id", ""),
            m.get("domain", ""),
            m.get("severity", "error"),
            m.get("source", ""),
            m.get("timestamp_s"),
            m.get("line", ""),
            m.get("table_sha256", ""),
        )

    b_other = [
        _non_seq_key(m)
        for m in b_recorded
        if not (isinstance(b_max_seq, int) and m.get("source") == "kernel" and isinstance(m.get("seq"), int))
    ]
    a_other = [
        _non_seq_key(m)
        for m in a_recorded
        if not (isinstance(b_max_seq, int) and m.get("source") == "kernel" and isinstance(m.get("seq"), int))
    ]
    for item in _counter_diff_items(b_other, a_other):
        rid, dom, sev, src, ts_s, ln, t_sha = item
        new_matches.append(
            {
                "id": rid,
                "domain": dom,
                "severity": sev,
                "source": src,
                "seq": None,
                "timestamp_s": ts_s,
                "line": ln,
                "table_sha256": t_sha,
            }
        )
    return new_matches, all_meta


def classify_fault_diff(diff: Mapping[str, Any], *, stage: str | None = None) -> dict[str, Any] | None:
    """Classify a `diff_fault_snapshots` result using the closed 8-class failure taxonomy."""
    status = str(diff.get("status") or "").strip().upper()
    if status == "CLEAN":
        return None
    lc = diff.get("logcat") or {}
    cont = diff.get("continuity") or {}
    lc_gap_reason = lc.get("gap_reason")
    kernel_disc = cont.get("discontinuity_reason")
    gap_detected = bool(diff.get("gap_detected")) or bool(lc_gap_reason)

    if status == "FAULTS_DETECTED":
        total_new_faults = int(diff.get("total_new_faults") or 0)
        return classify_failure_outcome(
            FAILURE_SUSPECTED_DRIVER_FAULT,
            reason="device_fault_detected",
            stage=stage,
            details={
                "outcome_kind": "device_fault",
                "evidence_valid": not gap_detected,
                "fault_status": "FAULTS_DETECTED",
                "total_new_faults": total_new_faults,
            },
        )

    reason = lc_gap_reason or kernel_disc or "continuity_gap"
    return classify_failure_outcome(
        FAILURE_CAPTURE_FAILURE,
        reason=f"invalid_evidence:{reason}",
        summary="Fault capture continuity gap (invalid evidence, not a device fault).",
        stage=stage,
        details={
            "outcome_kind": "invalid_evidence",
            "evidence_valid": False,
            "fault_status": "GAP_DETECTED",
            "logcat_gap_reason": lc_gap_reason,
            "kernel_discontinuity": kernel_disc,
        },
    )


def diff_fault_snapshots(
    before: dict,
    after: dict,
    *,
    signatures: Sequence[str | Path | dict[str, Any]] | None = None,
) -> dict:
    """Compute exact fault deltas, 3-state per-source verdicts, and cursor continuity across two snapshots."""
    sig_tables = load_signature_tables(signatures)

    # 1. Logcat delta
    lc_b = before.get("logcat") or {}
    lc_a = after.get("logcat") or {}
    lc_since = _logcat_since(before)
    lc_gap = _logcat_gap_reason(before, after, sig_tables)
    b_matches = [(m.get("category", ""), m.get("line", "")) for m in lc_b.get("matches", [])]
    a_matches = [
        (m.get("category", ""), m.get("line", ""))
        for m in lc_a.get("matches", [])
        if lc_since is None or (ts := _logcat_ts(m.get("line", ""))) is None or ts >= lc_since
    ]
    new_lc_pairs = _counter_diff_items(b_matches, a_matches)
    new_lc_matches = [{"category": cat, "line": ln} for cat, ln in new_lc_pairs]
    lc_cat_counts: dict[str, int] = {}
    for cat, _ in new_lc_pairs:
        lc_cat_counts[cat] = lc_cat_counts.get(cat, 0) + 1

    # 2. Dropbox delta (prefer entry diff when entries present; else count delta)
    db_b = before.get("dropbox") or {}
    db_a = after.get("dropbox") or {}
    db_readable = bool(db_b.get("readable", True) and db_a.get("readable", True))
    b_entries = db_b.get("entries") or []
    a_entries = db_a.get("entries") or []
    db_deltas = {"anr": 0, "native_crash": 0, "tombstone": 0, "crash": 0}
    new_db_entries: list[dict] = []
    if b_entries or a_entries:
        b_pairs = [(e.get("timestamp", ""), e.get("tag", "")) for e in b_entries]
        a_pairs = [(e.get("timestamp", ""), e.get("tag", "")) for e in a_entries]
        new_pairs = _counter_diff_items(b_pairs, a_pairs)
        for ts, tag in new_pairs:
            new_db_entries.append({"timestamp": ts, "tag": tag})
            low = tag.lower()
            if "anr" in low:
                db_deltas["anr"] += 1
            elif "native_crash" in low:
                db_deltas["native_crash"] += 1
            elif "tombstone" in low:
                db_deltas["tombstone"] += 1
            elif "crash" in low:
                db_deltas["crash"] += 1
    else:
        bc = db_b.get("counts") or {}
        ac = db_a.get("counts") or {}
        for k in db_deltas:
            db_deltas[k] = max(0, int(ac.get(k, 0)) - int(bc.get(k, 0)))

    # 3. Kernel delta & cursor continuity (wrap / gap / reboot)
    k_b = before.get("kernel") or {}
    k_a = after.get("kernel") or {}
    kb_readable = bool(k_b.get("readable"))
    ka_readable = bool(k_a.get("readable"))
    boot_b = before.get("boot_id") or k_b.get("boot_id")
    boot_a = after.get("boot_id") or k_a.get("boot_id")

    boot_reset = bool(boot_b and boot_a and boot_b != boot_a) or bool(k_a.get("boot_reset"))
    wrap_detected = False
    gap_detected = False
    discontinuity_reason: str | None = None

    new_k_events: list[dict] = []
    k_deltas: dict[str, int] = {name: 0 for name, _ in _KERNEL_PATTERNS}

    if kb_readable and ka_readable:
        b_min_seq = k_b.get("min_seq")
        b_max_seq = k_b.get("max_seq")
        a_min_seq = k_a.get("min_seq")
        a_max_seq = k_a.get("max_seq")
        b_min_ts = k_b.get("min_ts_s")
        b_max_ts = k_b.get("max_ts_s")
        a_min_ts = k_a.get("min_ts_s")
        a_max_ts = k_a.get("max_ts_s")

        # Monotonic sequence or clock regression across snapshots => device reboot
        if isinstance(b_max_seq, int) and isinstance(a_max_seq, int) and a_max_seq < b_max_seq:
            boot_reset = True
        if (
            b_max_ts is not None
            and a_max_ts is not None
            and float(a_max_ts) + 1e-3 < float(b_max_ts)
        ):
            boot_reset = True
        if k_a.get("seq_regression") or k_a.get("clock_regression"):
            boot_reset = True

        if boot_reset:
            gap_detected = True
            discontinuity_reason = "reboot"
        elif k_b.get("source") == "kmsg" and k_a.get("source") == "kmsg":
            if isinstance(b_max_seq, int) and isinstance(a_min_seq, int) and a_min_seq > b_max_seq + 1:
                if b_min_seq is None or a_min_seq > int(b_min_seq):
                    wrap_detected = True
                    gap_detected = True
                    discontinuity_reason = "wrap"
                else:
                    gap_detected = True
                    discontinuity_reason = "gap"
            else:
                post_gaps = [
                    g
                    for g in (k_a.get("internal_seq_gaps") or [])
                    if len(g) == 2 and (not isinstance(b_max_seq, int) or g[1] > b_max_seq)
                ]
                if post_gaps:
                    gap_detected = True
                    discontinuity_reason = "gap"
                elif bool(k_a.get("wrap_detected")):
                    wrap_detected = True
                    gap_detected = True
                    discontinuity_reason = "wrap"
                elif bool(k_a.get("gap_detected")):
                    gap_detected = True
                    discontinuity_reason = "gap"
        else:
            b_anchor = k_b.get("tail_anchor")
            a_records = k_a.get("records") or []
            if (
                b_max_ts is not None
                and a_min_ts is not None
                and float(a_min_ts) > float(b_max_ts)
            ):
                wrap_detected = True
                gap_detected = True
                discontinuity_reason = "wrap"
            elif b_anchor and a_records and not _anchor_present_in_records(b_anchor, a_records):
                if b_min_ts is not None and a_min_ts is not None and float(a_min_ts) > float(b_min_ts):
                    wrap_detected = True
                    gap_detected = True
                    discontinuity_reason = "wrap"
                else:
                    gap_detected = True
                    discontinuity_reason = "gap"
            elif bool(k_a.get("internal_gap_detected")):
                gap_detected = True
                discontinuity_reason = "gap"
            elif bool(k_a.get("wrap_detected")):
                wrap_detected = True
                gap_detected = True
                discontinuity_reason = "wrap"
            elif bool(k_a.get("gap_detected")):
                gap_detected = True
                discontinuity_reason = "gap"

        if k_b.get("source") == "kmsg" and k_a.get("source") == "kmsg":
            if not boot_reset and isinstance(b_max_seq, int):
                for ev in k_a.get("events", []):
                    if isinstance(ev.get("seq"), int) and ev["seq"] > b_max_seq:
                        new_k_events.append(ev)
            else:
                new_k_events = list(k_a.get("events", []))
        else:
            if boot_reset:
                new_k_events = list(k_a.get("events", []))
            else:
                b_ev = [(ev.get("timestamp_s"), ev.get("category", ""), ev.get("line", "")) for ev in k_b.get("events", [])]
                a_ev = [(ev.get("timestamp_s"), ev.get("category", ""), ev.get("line", "")) for ev in k_a.get("events", [])]
                for ts_s, cat, ln in _counter_diff_items(b_ev, a_ev):
                    item: dict[str, Any] = {"category": cat, "line": ln}
                    if ts_s is not None:
                        item["timestamp_s"] = ts_s
                    new_k_events.append(item)

        for ev in new_k_events:
            cat = ev.get("category", "")
            if cat in k_deltas:
                k_deltas[cat] += 1
    elif kb_readable and not ka_readable:
        gap_detected = True
        discontinuity_reason = "source_lost"
    elif not kb_readable and ka_readable:
        discontinuity_reason = "unavailable"
        new_k_events = list(k_a.get("events", []))
        for ev in new_k_events:
            cat = ev.get("category", "")
            if cat in k_deltas:
                k_deltas[cat] += 1
    else:
        discontinuity_reason = "unavailable"

    continuity_ok = bool(kb_readable and ka_readable and discontinuity_reason is None)

    # 4. PVR delta
    pvr_b = before.get("pvr") or {}
    pvr_a = after.get("pvr") or {}
    pvr_readable = bool(pvr_b.get("readable") and pvr_a.get("readable"))
    pvr_hwr_delta: int | None = None
    pvr_rec_delta: int | None = None
    pvr_new_lockup = False
    if pvr_readable:
        if isinstance(pvr_b.get("hwr_count"), int) and isinstance(pvr_a.get("hwr_count"), int):
            pvr_hwr_delta = max(0, pvr_a["hwr_count"] - pvr_b["hwr_count"])
        if isinstance(pvr_b.get("recovery_count"), int) and isinstance(pvr_a.get("recovery_count"), int):
            pvr_rec_delta = max(0, pvr_a["recovery_count"] - pvr_b["recovery_count"])
        pvr_new_lockup = bool(pvr_a.get("lockup_detected") and not pvr_b.get("lockup_detected"))

    # 5. External signature deltas
    new_sig_matches, all_sig_meta = _diff_signature_matches(
        before, after, sig_tables, boot_reset=boot_reset, logcat_since=lc_since
    )
    sig_counts_by_id: dict[str, int] = {}
    sig_counts_by_domain: dict[str, int] = {}
    sig_sources_faulted: set[str] = set()
    sig_domains_faulted: set[str] = set()
    for m in new_sig_matches:
        rid = str(m.get("id", ""))
        dom = str(m.get("domain", "custom"))
        sig_counts_by_id[rid] = sig_counts_by_id.get(rid, 0) + 1
        sig_counts_by_domain[dom] = sig_counts_by_domain.get(dom, 0) + 1
        sig_sources_faulted.add(str(m.get("source", "")))
        sig_domains_faulted.add(dom)

    # Unclassified dropbox tags (service restarts, etc.) also appear in healthy runs: warn, never fault.
    sig_dropbox_lines = [str(m.get("line", "")) for m in new_sig_matches if m.get("source") == "dropbox"]
    unclassified: dict[str, int] = {}
    for entry in new_db_entries:
        ts_str, tag = entry["timestamp"], entry["tag"]
        if any(k in tag.lower() for k in ("anr", "crash", "tombstone")):
            continue
        if any(ln.startswith(f"{ts_str} {tag} (") for ln in sig_dropbox_lines):
            continue
        unclassified[tag] = unclassified.get(tag, 0) + 1
    warnings = [{"source": "dropbox", "tag": tag, "count": n} for tag, n in sorted(unclassified.items())]

    total_new_faults = (
        len(new_lc_matches)
        + db_deltas["anr"]
        + db_deltas["native_crash"]
        + db_deltas["tombstone"]
        + db_deltas["crash"]
        + len(new_k_events)
        + (pvr_hwr_delta or 0)
        + (pvr_rec_delta or 0)
        + (1 if pvr_new_lockup else 0)
        + len(new_sig_matches)
    )

    # 3-state per-source verdicts ("clean" / "fault" / "unavailable")
    if len(new_lc_matches) > 0 or "logcat" in sig_sources_faulted:
        lc_verdict = "fault"
    elif lc_gap:
        lc_verdict = "unavailable"
    else:
        lc_verdict = "clean"

    if sum(db_deltas.values()) > 0 or "dropbox" in sig_sources_faulted:
        db_verdict = "fault"
    elif not db_readable:
        db_verdict = "unavailable"
    else:
        db_verdict = "clean"

    if len(new_k_events) > 0 or "kernel" in sig_sources_faulted:
        k_verdict = "fault"
    elif not (kb_readable and ka_readable) or not continuity_ok:
        # Unreadable kernel sources OR broken continuity (wrap/gap/reboot) NEVER produce a false "clean"
        k_verdict = "unavailable"
    else:
        k_verdict = "clean"

    if (pvr_hwr_delta or 0) > 0 or (pvr_rec_delta or 0) > 0 or pvr_new_lockup or "pvr" in sig_sources_faulted:
        pvr_verdict = "fault"
    elif not pvr_readable:
        pvr_verdict = "unavailable"
    else:
        pvr_verdict = "clean"

    source_verdicts: dict[str, str] = {
        "kernel": k_verdict,
        "logcat": lc_verdict,
        "dropbox": db_verdict,
        "pvr": pvr_verdict,
    }

    # Domain verdicts across freshly passed tables + tables carried in snapshots
    domain_verdicts = _compute_domain_verdicts(sig_tables, source_verdicts, sig_domains_faulted)
    for meta in all_sig_meta:
        for dom in meta.get("domains") or ([meta["domain"]] if meta.get("domain") else []):
            if dom not in domain_verdicts:
                if dom in sig_domains_faulted:
                    domain_verdicts[dom] = "fault"
                else:
                    b_dv = (before.get("domain_verdicts") or {}).get(dom)
                    a_dv = (after.get("domain_verdicts") or {}).get(dom)
                    if b_dv == "unavailable" or a_dv == "unavailable" or "unavailable" in (k_verdict, lc_verdict):
                        domain_verdicts[dom] = "unavailable"
                    else:
                        domain_verdicts[dom] = "clean"
    for dom, dom_verdict in domain_verdicts.items():
        if dom not in source_verdicts:
            source_verdicts[dom] = dom_verdict

    if total_new_faults > 0:
        status = "FAULTS_DETECTED"
    elif gap_detected or lc_gap:
        status = "GAP_DETECTED"
    else:
        status = "CLEAN"

    any_gap = bool(gap_detected or bool(lc_gap))
    evidence_valid = not any_gap
    invalid_evidence = any_gap
    if status == "CLEAN":
        outcome_kind = "clean"
    elif status == "GAP_DETECTED":
        outcome_kind = "invalid_evidence"
    else:
        outcome_kind = "device_fault"

    result = {
        "status": status,
        "clean": status == "CLEAN",
        "boot_reset": boot_reset,
        "wrap_detected": wrap_detected,
        "gap_detected": any_gap,
        "evidence_valid": evidence_valid,
        "invalid_evidence": invalid_evidence,
        "outcome_kind": outcome_kind,
        "total_new_faults": total_new_faults,
        "warnings": warnings,
        "source_verdicts": source_verdicts,
        "domain_verdicts": domain_verdicts,
        "continuity": {
            "source": k_a.get("source") or k_b.get("source") or "none",
            "readable": bool(kb_readable and ka_readable),
            "continuity_ok": continuity_ok,
            "discontinuity_reason": discontinuity_reason,
            "wrap_detected": wrap_detected,
            "gap_detected": gap_detected,
            "reboot_detected": boot_reset,
            "boot_id_before": boot_b,
            "boot_id_after": boot_a,
        },
        "signature_tables": all_sig_meta,
        "signature_matches": {
            "new_count": len(new_sig_matches),
            "counts_by_id": sig_counts_by_id,
            "counts_by_domain": sig_counts_by_domain,
            "new_matches": new_sig_matches,
        },
        "logcat": {
            "new_count": len(new_lc_matches),
            "counts": lc_cat_counts,
            "new_matches": new_lc_matches,
            "since_device_time_s": lc_since,
            "gap_reason": lc_gap,
            "env_lines_excluded": lc_a.get("env_lines_excluded", 0),
        },
        "dropbox": {
            "anr_delta": db_deltas["anr"],
            "native_crash_delta": db_deltas["native_crash"],
            "tombstone_delta": db_deltas["tombstone"],
            "crash_delta": db_deltas["crash"],
            "new_entries": new_db_entries,
        },
        "kernel": {
            "readable": ka_readable,
            "source": k_a.get("source"),
            "boot_reset": boot_reset,
            "wrap_detected": wrap_detected,
            "gap_detected": gap_detected,
            "discontinuity_reason": discontinuity_reason,
            "new_count": len(new_k_events),
            "counts": k_deltas,
            "new_events": new_k_events,
        },
        "pvr": {
            "readable": pvr_readable,
            "hwr_delta": pvr_hwr_delta,
            "recovery_delta": pvr_rec_delta,
        },
    }
    result["failure_outcome"] = classify_fault_diff(result)
    return result


_DEVFREQ_PROBE = (
    'for d in /sys/class/devfreq/*; do [ -d "$d" ] || continue; '
    'for k in cur_freq max_freq min_freq; do '
    '[ -r "$d/$k" ] && echo "FILE:$d/$k=$(head -n 1 "$d/$k" 2>/dev/null)"; done; done'
)


def check_stuck_gpu(
    adb: Any,
    *,
    samples: int = 3,
    interval_s: float = 0.5,
    vulkan_probe: Callable[[Any], Any] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict:
    """Preflight GPU wedge detector checking devfreq pinning, PVR lockup, and optional Vulkan probe."""
    sleep = sleep_fn or time.sleep
    n_samples = max(1, int(samples))
    gpu_samples: list[dict[str, Any]] = []

    for idx in range(n_samples):
        raw = _safe_shell(adb, _DEVFREQ_PROBE + "; true")
        sysfs_map, _, _ = _parse_probe_output(raw)
        devfreq = parse_devfreq(sysfs_map)
        if devfreq.get("gpu") is not None:
            gpu_samples.append(devfreq["gpu"])
        if idx + 1 < n_samples and interval_s > 0:
            sleep(interval_s)

    pvr_raw = _safe_shell(adb, "cat", "/proc/pvr/gpu00/debug_dump")
    pvr_info = parse_pvr_debug_dump(pvr_raw, adb=adb)

    reasons: list[str] = []
    if len(gpu_samples) == n_samples:
        pinned = all(
            (s.get("max_freq") or 0) > 0
            and (s.get("min_freq") is None or s["max_freq"] > s["min_freq"])
            and (s.get("cur_freq") or 0) >= s["max_freq"]
            for s in gpu_samples
        )
        if pinned:
            reasons.append("GPU frequency pinned at max_freq across all idle samples")

    if pvr_info.get("readable") and pvr_info.get("lockup_detected"):
        reasons.append("PVR debug_dump reports GPU lockup or unresponsive firmware")

    vulkan_probe_ok: bool | None = None
    if vulkan_probe is not None:
        try:
            res = vulkan_probe(adb)
            if isinstance(res, dict):
                vulkan_probe_ok = bool(res.get("ok", True))
            else:
                vulkan_probe_ok = bool(res)
            if not vulkan_probe_ok:
                reasons.append("vulkan_probe reported failure")
        except Exception as exc:
            vulkan_probe_ok = False
            reasons.append(f"vulkan_probe error: {redact_text(str(exc), adb)}")

    wedged = len(reasons) > 0
    from .provenance import collect_runtime_provenance

    return redact_obj(
        {
            "ok": not wedged,
            "wedged": wedged,
            "reasons": reasons,
            "gpu_freq_readable": bool(gpu_samples),
            "gpu_samples": gpu_samples,
            "pvr": pvr_info,
            "vulkan_probe_ok": vulkan_probe_ok,
            "degraded": (not gpu_samples) and (not pvr_info.get("readable")) and (vulkan_probe is None),
            "runtime_provenance": collect_runtime_provenance(redact_paths=False),
        },
        adb,
    )


def register_faults_cli(sub: argparse._SubParsersAction, device_parent: argparse.ArgumentParser) -> None:
    flt = sub.add_parser("faults", help="capture and diff crash, ANR, kernel, GPU, and domain signature faults")
    flt_sub = flt.add_subparsers(dest="faults_command", required=True)

    snap = flt_sub.add_parser("snapshot", help="capture a bounded fault snapshot", parents=[device_parent])
    snap.add_argument("--logcat-lines", type=int, help="read only the last N logcat lines (default: all retained)")
    snap.add_argument("--cursor", metavar="PATH", help="kernel kmsg/dmesg cursor file")
    snap.add_argument(
        "--signatures",
        action="append",
        default=[],
        metavar="PATH.json",
        help="repeatable external fault-signature JSON table path",
    )
    snap.add_argument("--out", metavar="PATH", help="write snapshot JSON to file")
    _add_optional_flag(snap, "--json", action="store_true", help="emit JSON output")

    df = flt_sub.add_parser("diff", help="diff two fault snapshot JSON files")
    df.add_argument("before", help="path to before snapshot JSON")
    df.add_argument("after", help="path to after snapshot JSON")
    df.add_argument(
        "--signatures",
        action="append",
        default=[],
        metavar="PATH.json",
        help="repeatable external fault-signature JSON table path",
    )
    _add_optional_flag(df, "--json", action="store_true", help="emit JSON output")

    cg = flt_sub.add_parser("check-gpu", help="run preflight GPU wedge detector", parents=[device_parent])
    cg.add_argument("--samples", type=int, default=3, help="devfreq sample count")
    cg.add_argument("--interval", type=float, default=0.5, help="seconds between samples")
    _add_optional_flag(cg, "--json", action="store_true", help="emit JSON output")

    wr = flt_sub.add_parser(
        "wrap",
        help="wrap a device command with before/after fault diffing",
        parents=[device_parent],
    )
    wr.add_argument("--logcat-lines", type=int, help="read only the last N logcat lines (default: all retained)")
    wr.add_argument("--cursor", metavar="PATH", help="kernel kmsg/dmesg cursor file")
    wr.add_argument(
        "--signatures",
        action="append",
        default=[],
        metavar="PATH.json",
        help="repeatable external fault-signature JSON table path",
    )
    wr.add_argument("--check-gpu", action="store_true", help="run preflight GPU wedge check before command")
    _add_optional_flag(wr, "--json", action="store_true", help="emit JSON output")
    wr.add_argument("wrap_cmd", nargs=argparse.REMAINDER, help="device command to execute (prefix with --)")


def _format_diff_line(diff: dict[str, Any]) -> str:
    warns = ",".join(f"{w['tag']}:{w['count']}" for w in diff["warnings"]) or "none"
    line = f"status={diff['status']} new_faults={diff['total_new_faults']} gap={diff['gap_detected']} warnings={warns}"
    reason = diff["logcat"]["gap_reason"]
    return f"{line} logcat_gap={reason}" if reason else line


def handle_faults_cli(adb: Any, args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    cmd = getattr(args, "faults_command", None)
    sig_paths = list(getattr(args, "signatures", None) or [])

    try:
        if cmd == "diff":
            before = json.loads(Path(args.before).read_text(encoding="utf-8"))
            after = json.loads(Path(args.after).read_text(encoding="utf-8"))
            diff = redact_obj(diff_fault_snapshots(before, after, signatures=sig_paths), adb)
            if as_json:
                print(json.dumps(diff, indent=2))
            else:
                print(_format_diff_line(diff))
            return 0 if diff["clean"] else 3

        if cmd == "snapshot":
            snap = capture_fault_snapshot(
                adb,
                logcat_lines=args.logcat_lines,
                cursor_path=args.cursor,
                signatures=sig_paths,
            )
            if args.out:
                out_path = Path(args.out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")
            if as_json or not args.out:
                # `--out` keeps the full window; stdout keeps the short tail it always had.
                lc = snap["logcat"]
                shown = lc["lines"][-_MAX_BUFFER_RECORDS:]
                dropped = lc["lines_dropped"] + len(lc["lines"]) - len(shown)
                print(json.dumps({**snap, "logcat": {**lc, "lines": shown, "lines_dropped": dropped}}, indent=2))
            return 0

        if cmd == "check-gpu":
            res = check_stuck_gpu(adb, samples=args.samples, interval_s=args.interval)
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                note = " (no readable GPU state: health not verified)" if res["degraded"] else ""
                print(
                    f"gpu ok={res['ok']} wedged={res['wedged']} degraded={res['degraded']} "
                    f"reasons={res['reasons']}{note}"
                )
            return 0 if res["ok"] else 3

        if cmd == "wrap":
            raw_cmd = list(getattr(args, "wrap_cmd", []) or [])
            if raw_cmd and raw_cmd[0] == "--":
                raw_cmd = raw_cmd[1:]
            if not raw_cmd:
                msg = "faults wrap requires a device command after '--'"
                if as_json:
                    print(json.dumps({"ok": False, "error": msg}))
                else:
                    print(f"error: {msg}", file=sys.stderr)
                return 2

            loaded_sigs = load_signature_tables(sig_paths)
            if getattr(args, "check_gpu", False):
                gpu_res = check_stuck_gpu(adb)
                if gpu_res["wedged"]:
                    if as_json:
                        print(json.dumps({"ok": False, "gpu_preflight": gpu_res}, indent=2))
                    else:
                        print(f"error: GPU wedge detected: {', '.join(gpu_res['reasons'])}", file=sys.stderr)
                    return 3

            before = capture_fault_snapshot(
                adb,
                logcat_lines=args.logcat_lines,
                cursor_path=args.cursor,
                signatures=loaded_sigs,
            )
            cmd_ok = True
            cmd_error: str | None = None
            cmd_stdout = ""
            drain: LogcatDrain | None = None
            if args.logcat_lines is None and hasattr(adb, "_prefix"):
                drain = LogcatDrain(adb, signatures=loaded_sigs)
            try:
                if drain is not None:
                    drain.start()
                try:
                    cmd_stdout = adb.shell(*raw_cmd, timeout=120.0)
                except Exception as exc:
                    cmd_ok = False
                    cmd_error = redact_text(str(exc), adb)

                after = capture_fault_snapshot(
                    adb,
                    logcat_lines=args.logcat_lines,
                    cursor_path=args.cursor,
                    signatures=loaded_sigs,
                    logcat_drain=drain,
                )
            finally:
                if drain is not None:
                    drain.stop()
            diff = diff_fault_snapshots(before, after, signatures=loaded_sigs)
            ok = cmd_ok and diff["clean"]
            payload = redact_obj(
                {
                    "ok": ok,
                    "command": raw_cmd,
                    "cmd_ok": cmd_ok,
                    "cmd_error": cmd_error,
                    "stdout": cmd_stdout.strip()[:2000] if cmd_stdout else "",
                    "diff": diff,
                },
                adb,
            )
            if as_json:
                print(json.dumps(payload, indent=2))
            else:
                print(f"wrap ok={ok} {_format_diff_line(diff)}")
            if not diff["clean"]:
                return 3
            return 0 if cmd_ok else 1
    except (FaultsError, OSError, ValueError) as exc:
        msg = redact_text(str(exc), adb)
        if as_json:
            print(json.dumps({"ok": False, "error": msg, "exit_code": 2}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 2

    return 2
