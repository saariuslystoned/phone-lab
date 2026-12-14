"""Crash, ANR, kernel ring-buffer, and GPU fault capture and diffing."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from .vitals import _add_optional_flag, _parse_probe_output, _safe_shell, parse_devfreq, redact_obj, redact_text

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
_DROPBOX_ENTRY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+(\S+)\s+\(([^)]*)\)")

_MAX_MATCHED_LINES = 200


class FaultsError(Exception):
    """Fault capture or validation error."""


def parse_logcat_faults(text: str, *, adb: Any = None) -> dict:
    """Scan bounded logcat output for Java crashes, native signals, ANRs, and GPU faults."""
    counts: dict[str, int] = {name: 0 for name, _ in _LOGCAT_PATTERNS}
    matches: list[dict[str, str]] = []
    lines = text.splitlines()

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        matched_cat: str | None = None
        for cat, pat in _LOGCAT_PATTERNS:
            if pat.search(line):
                counts[cat] += 1
                if matched_cat is None:
                    matched_cat = cat
        if matched_cat is not None and len(matches) < _MAX_MATCHED_LINES:
            matches.append({"category": matched_cat, "line": redact_text(line, adb)})

    return {
        "readable": True,
        "lines_scanned": len(lines),
        "total_matches": len(matches) if sum(counts.values()) <= _MAX_MATCHED_LINES else sum(counts.values()),
        "counts": counts,
        "matches": matches,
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
        entries.append({
            "timestamp": ts_str,
            "tag": redact_text(tag, adb),
            "detail": redact_text(detail, adb),
        })

    return {
        "readable": True,
        "total_entries": len(entries),
        "counts": counts,
        "entries": entries[-_MAX_MATCHED_LINES:],
    }


def parse_kmsg(text: str, *, adb: Any = None) -> dict:
    """Parse `/dev/kmsg` `prio,seq,usec,flags;msg` lines."""
    seqs: list[int] = []
    counts: dict[str, int] = {name: 0 for name, _ in _KERNEL_PATTERNS}
    events: list[dict[str, Any]] = []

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
        seqs.append(seq)

        matched_cat: str | None = None
        for cat, pat in _KERNEL_PATTERNS:
            if pat.search(msg):
                counts[cat] += 1
                if matched_cat is None:
                    matched_cat = cat
        if matched_cat is not None and len(events) < _MAX_MATCHED_LINES:
            events.append({
                "seq": seq,
                "usec": usec,
                "category": matched_cat,
                "line": redact_text(msg.strip(), adb),
            })

    if not seqs:
        return {
            "readable": False,
            "source": "kmsg",
            "min_seq": None,
            "max_seq": None,
            "counts": counts,
            "events": [],
        }

    return {
        "readable": True,
        "source": "kmsg",
        "min_seq": min(seqs),
        "max_seq": max(seqs),
        "counts": counts,
        "events": events,
    }


def parse_dmesg(text: str, *, adb: Any = None) -> dict:
    """Parse `dmesg` lines as fallback when `/dev/kmsg` is unavailable."""
    counts: dict[str, int] = {name: 0 for name, _ in _KERNEL_PATTERNS}
    events: list[dict[str, Any]] = []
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
                "counts": counts,
                "events": [],
            }
        valid_lines += 1
        m = _DMESG_LINE_RE.match(line)
        ts_s = float(m.group(1)) if m else None
        msg = m.group(2) if m else line

        matched_cat: str | None = None
        for cat, pat in _KERNEL_PATTERNS:
            if pat.search(msg):
                counts[cat] += 1
                if matched_cat is None:
                    matched_cat = cat
        if matched_cat is not None and len(events) < _MAX_MATCHED_LINES:
            events.append({
                "seq": None,
                "timestamp_s": ts_s,
                "category": matched_cat,
                "line": redact_text(msg.strip(), adb),
            })

    if valid_lines == 0:
        return {
            "readable": False,
            "source": "dmesg",
            "min_seq": None,
            "max_seq": None,
            "counts": counts,
            "events": [],
        }

    return {
        "readable": True,
        "source": "dmesg",
        "min_seq": None,
        "max_seq": None,
        "counts": counts,
        "events": events,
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
        }

    hwr_explicit: int | None = None
    rec_explicit: int | None = None
    hwr_lines = 0
    rec_lines = 0
    lockup = False
    matched_lines: list[str] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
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
                matched_lines.append(redact_text(line, adb))

    hwr_count = hwr_explicit if hwr_explicit is not None else hwr_lines
    recovery_count = rec_explicit if rec_explicit is not None else rec_lines
    return {
        "readable": True,
        "present": True,
        "hwr_count": hwr_count,
        "recovery_count": recovery_count,
        "lockup_detected": lockup,
        "lines": matched_lines,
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


def capture_fault_snapshot(
    adb: Any,
    *,
    logcat_lines: int = 400,
    cursor_path: str | Path | None = None,
) -> dict:
    """Capture a bounded fault snapshot across logcat, dropbox, kernel ring buffer, and PVR debug_dump."""
    captured_at = time.time()

    # 1. Bounded logcat
    try:
        lc_raw = adb.shell(
            "logcat", "-d", "-b", "crash,main,system", "-v", "threadtime", "-t", str(int(logcat_lines))
        )
        logcat_info = parse_logcat_faults(lc_raw, adb=adb)
    except Exception as exc:
        logcat_info = {
            "readable": False,
            "error": redact_text(str(exc), adb),
            "lines_scanned": 0,
            "total_matches": 0,
            "counts": {name: 0 for name, _ in _LOGCAT_PATTERNS},
            "matches": [],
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
        kernel_info = parse_dmesg(dmesg_raw, adb=adb) if dmesg_raw.strip() else {
            "readable": False,
            "source": "none",
            "min_seq": None,
            "max_seq": None,
            "counts": {name: 0 for name, _ in _KERNEL_PATTERNS},
            "events": [],
        }

    kernel_info["boot_id"] = boot_id
    kernel_info["boot_reset"] = False
    kernel_info["gap_detected"] = False
    kernel_info["events_since_cursor"] = list(kernel_info.get("events", []))

    if cursor_path is not None and kernel_info.get("readable"):
        cpath = Path(cursor_path)
        prev = _read_cursor(cpath)
        if prev is not None:
            prev_boot = prev.get("boot_id")
            prev_seq = prev.get("last_seq")
            if prev_boot and boot_id and prev_boot != boot_id:
                kernel_info["boot_reset"] = True
                kernel_info["gap_detected"] = True
            elif isinstance(prev_seq, int) and kernel_info.get("min_seq") is not None:
                if kernel_info["min_seq"] > prev_seq + 1:
                    kernel_info["gap_detected"] = True
                kernel_info["events_since_cursor"] = [
                    ev for ev in kernel_info.get("events", [])
                    if isinstance(ev.get("seq"), int) and ev["seq"] > prev_seq
                ]
        _write_cursor(
            cpath,
            {
                "boot_id": boot_id,
                "source": kernel_info.get("source"),
                "last_seq": kernel_info.get("max_seq"),
                "updated_at": captured_at,
            },
        )

    # 4. /proc/pvr/gpu00/debug_dump
    pvr_raw = _safe_shell(adb, "cat", "/proc/pvr/gpu00/debug_dump")
    pvr_info = parse_pvr_debug_dump(pvr_raw, adb=adb)

    snap = {
        "captured_at": captured_at,
        "boot_id": boot_id,
        "logcat": logcat_info,
        "dropbox": dropbox_info,
        "kernel": kernel_info,
        "pvr": pvr_info,
    }
    return redact_obj(snap, adb)


def _counter_diff_items(before_items: list[tuple[str, str]], after_items: list[tuple[str, str]]) -> list[tuple[str, str]]:
    c_before = Counter(before_items)
    c_after = Counter(after_items)
    diff = c_after - c_before
    out: list[tuple[str, str]] = []
    for key, count in diff.items():
        out.extend([key] * count)
    return out


def diff_fault_snapshots(before: dict, after: dict) -> dict:
    """Compute exact fault and gap deltas between two fault snapshots."""
    # 1. Logcat delta
    lc_b = before.get("logcat") or {}
    lc_a = after.get("logcat") or {}
    b_matches = [(m.get("category", ""), m.get("line", "")) for m in lc_b.get("matches", [])]
    a_matches = [(m.get("category", ""), m.get("line", "")) for m in lc_a.get("matches", [])]
    new_lc_pairs = _counter_diff_items(b_matches, a_matches)
    new_lc_matches = [{"category": cat, "line": ln} for cat, ln in new_lc_pairs]
    lc_cat_counts: dict[str, int] = {}
    for cat, _ in new_lc_pairs:
        lc_cat_counts[cat] = lc_cat_counts.get(cat, 0) + 1

    # 2. Dropbox delta (prefer entry diff when entries present; else count delta)
    db_b = before.get("dropbox") or {}
    db_a = after.get("dropbox") or {}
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

    # 3. Kernel delta & gap detection
    k_b = before.get("kernel") or {}
    k_a = after.get("kernel") or {}
    boot_b = before.get("boot_id") or k_b.get("boot_id")
    boot_a = after.get("boot_id") or k_a.get("boot_id")
    boot_reset = bool(boot_b and boot_a and boot_b != boot_a) or bool(k_a.get("boot_reset"))
    gap_detected = boot_reset or bool(k_a.get("gap_detected"))

    new_k_events: list[dict] = []
    k_deltas: dict[str, int] = {name: 0 for name, _ in _KERNEL_PATTERNS}

    if k_b.get("readable") and k_a.get("readable"):
        if k_b.get("source") == "kmsg" and k_a.get("source") == "kmsg":
            b_max = k_b.get("max_seq")
            a_min = k_a.get("min_seq")
            a_max = k_a.get("max_seq")
            if not boot_reset and isinstance(b_max, int):
                if isinstance(a_min, int) and a_min > b_max + 1:
                    gap_detected = True
                if isinstance(a_max, int) and a_max < b_max:
                    gap_detected = True
                for ev in k_a.get("events", []):
                    if isinstance(ev.get("seq"), int) and ev["seq"] > b_max:
                        new_k_events.append(ev)
            else:
                new_k_events = list(k_a.get("events", []))
        else:
            b_ev = [(ev.get("category", ""), ev.get("line", "")) for ev in k_b.get("events", [])]
            a_ev = [(ev.get("category", ""), ev.get("line", "")) for ev in k_a.get("events", [])]
            for cat, ln in _counter_diff_items(b_ev, a_ev):
                new_k_events.append({"category": cat, "line": ln})
        for ev in new_k_events:
            cat = ev.get("category", "")
            if cat in k_deltas:
                k_deltas[cat] += 1
    elif not k_b.get("readable") and k_a.get("readable"):
        new_k_events = list(k_a.get("events", []))
        for ev in new_k_events:
            cat = ev.get("category", "")
            if cat in k_deltas:
                k_deltas[cat] += 1

    # 4. PVR delta
    pvr_b = before.get("pvr") or {}
    pvr_a = after.get("pvr") or {}
    pvr_hwr_delta: int | None = None
    pvr_rec_delta: int | None = None
    if pvr_b.get("readable") and pvr_a.get("readable"):
        if isinstance(pvr_b.get("hwr_count"), int) and isinstance(pvr_a.get("hwr_count"), int):
            pvr_hwr_delta = max(0, pvr_a["hwr_count"] - pvr_b["hwr_count"])
        if isinstance(pvr_b.get("recovery_count"), int) and isinstance(pvr_a.get("recovery_count"), int):
            pvr_rec_delta = max(0, pvr_a["recovery_count"] - pvr_b["recovery_count"])

    total_new_faults = (
        len(new_lc_matches)
        + db_deltas["anr"]
        + db_deltas["native_crash"]
        + db_deltas["tombstone"]
        + len(new_k_events)
        + (pvr_hwr_delta or 0)
        + (pvr_rec_delta or 0)
    )

    if total_new_faults > 0:
        status = "FAULTS_DETECTED"
    elif gap_detected:
        status = "GAP_DETECTED"
    else:
        status = "CLEAN"

    return {
        "status": status,
        "clean": status == "CLEAN",
        "boot_reset": boot_reset,
        "gap_detected": gap_detected,
        "total_new_faults": total_new_faults,
        "logcat": {
            "new_count": len(new_lc_matches),
            "counts": lc_cat_counts,
            "new_matches": new_lc_matches,
        },
        "dropbox": {
            "anr_delta": db_deltas["anr"],
            "native_crash_delta": db_deltas["native_crash"],
            "tombstone_delta": db_deltas["tombstone"],
            "crash_delta": db_deltas["crash"],
            "new_entries": new_db_entries,
        },
        "kernel": {
            "readable": bool(k_a.get("readable")),
            "source": k_a.get("source"),
            "boot_reset": boot_reset,
            "gap_detected": gap_detected,
            "new_count": len(new_k_events),
            "counts": k_deltas,
            "new_events": new_k_events,
        },
        "pvr": {
            "readable": bool(pvr_b.get("readable") and pvr_a.get("readable")),
            "hwr_delta": pvr_hwr_delta,
            "recovery_delta": pvr_rec_delta,
        },
    }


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
        },
        adb,
    )


def register_faults_cli(sub: argparse._SubParsersAction, device_parent: argparse.ArgumentParser) -> None:
    flt = sub.add_parser("faults", help="capture and diff crash, ANR, kernel, and GPU faults")
    flt_sub = flt.add_subparsers(dest="faults_command", required=True)

    snap = flt_sub.add_parser("snapshot", help="capture a bounded fault snapshot", parents=[device_parent])
    snap.add_argument("--logcat-lines", type=int, default=400, help="bounded logcat tail lines")
    snap.add_argument("--cursor", metavar="PATH", help="kernel kmsg cursor file")
    snap.add_argument("--out", metavar="PATH", help="write snapshot JSON to file")
    _add_optional_flag(snap, "--json", action="store_true", help="emit JSON output")

    df = flt_sub.add_parser("diff", help="diff two fault snapshot JSON files")
    df.add_argument("before", help="path to before snapshot JSON")
    df.add_argument("after", help="path to after snapshot JSON")
    _add_optional_flag(df, "--json", action="store_true", help="emit JSON output")

    cg = flt_sub.add_parser("check-gpu", help="run preflight GPU wedge detector", parents=[device_parent])
    cg.add_argument("--samples", type=int, default=3, help="devfreq sample count")
    cg.add_argument("--interval", type=float, default=0.5, help="seconds between samples")
    _add_optional_flag(cg, "--json", action="store_true", help="emit JSON output")

    wr = flt_sub.add_parser("wrap", help="wrap a device command with before/after fault diffing",
                            parents=[device_parent])
    wr.add_argument("--logcat-lines", type=int, default=400, help="bounded logcat tail lines")
    wr.add_argument("--cursor", metavar="PATH", help="kernel kmsg cursor file")
    wr.add_argument("--check-gpu", action="store_true", help="run preflight GPU wedge check before command")
    _add_optional_flag(wr, "--json", action="store_true", help="emit JSON output")
    wr.add_argument("wrap_cmd", nargs=argparse.REMAINDER, help="device command to execute (prefix with --)")


def handle_faults_cli(adb: Any, args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    cmd = getattr(args, "faults_command", None)

    if cmd == "diff":
        before = json.loads(Path(args.before).read_text(encoding="utf-8"))
        after = json.loads(Path(args.after).read_text(encoding="utf-8"))
        diff = diff_fault_snapshots(before, after)
        if as_json:
            print(json.dumps(diff, indent=2))
        else:
            print(f"status={diff['status']} new_faults={diff['total_new_faults']} gap={diff['gap_detected']}")
        return 0 if diff["clean"] else 3

    if cmd == "snapshot":
        snap = capture_fault_snapshot(adb, logcat_lines=args.logcat_lines, cursor_path=args.cursor)
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")
        if as_json or not args.out:
            print(json.dumps(snap, indent=2))
        return 0

    if cmd == "check-gpu":
        res = check_stuck_gpu(adb, samples=args.samples, interval_s=args.interval)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print(f"gpu ok={res['ok']} wedged={res['wedged']} reasons={res['reasons']}")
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

        if getattr(args, "check_gpu", False):
            gpu_res = check_stuck_gpu(adb)
            if gpu_res["wedged"]:
                if as_json:
                    print(json.dumps({"ok": False, "gpu_preflight": gpu_res}, indent=2))
                else:
                    print(f"error: GPU wedge detected: {', '.join(gpu_res['reasons'])}", file=sys.stderr)
                return 3

        before = capture_fault_snapshot(adb, logcat_lines=args.logcat_lines, cursor_path=args.cursor)
        cmd_ok = True
        cmd_error: str | None = None
        cmd_stdout = ""
        try:
            cmd_stdout = adb.shell(*raw_cmd, timeout=120.0)
        except Exception as exc:
            cmd_ok = False
            cmd_error = redact_text(str(exc), adb)

        after = capture_fault_snapshot(adb, logcat_lines=args.logcat_lines, cursor_path=args.cursor)
        diff = diff_fault_snapshots(before, after)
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
            print(f"wrap ok={ok} status={diff['status']} new_faults={diff['total_new_faults']}")
        if not diff["clean"]:
            return 3
        return 0 if cmd_ok else 1

    return 2
