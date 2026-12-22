"""Opt-in ICD driver telemetry (`FreePVRStats`) parsing and lineage correlation.

Implements the host-side ingestion contract for Schema v1 compact 1-line JSON
emitted over Android `liblog` with dedicated tag `FreePVRStats`.

Design invariants:
- The driver knows nothing about `phone-lab`; each side works without the other.
- Absent driver tag is reported as `unavailable` (never `0`, never a hang verdict).
- Streams are keyed by lineage `(pid, reporter_scope, device_id)` with
  `device_id=None` for `reporter_scope="process"`.
- Retired `counter_epoch` IDs are retained per lineage for the session so delayed
  records from retired epochs are always dropped.
- Pre-session rejection uses `CLOCK_MONOTONIC` (never `/proc/uptime`, which is
  `CLOCK_BOOTTIME` and diverges across suspend).
- A new epoch observed at `seq == 1` is distinguished from mid-epoch attach
  (`seq > 1`, zero-delta baseline).
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

DRIVER_STATS_TAG = "FreePVRStats"
DRIVER_STATS_SCHEMA = "phonelab.driver_stats.v1"
DRIVER_STATS_VERSION = 1
DRIVER_STATS_MAX_BYTES = 4096
DEFAULT_STREAM_STALE_MS = 3000.0
CLOCK_DOMAIN = "CLOCK_MONOTONIC"

REPORTER_SCOPES = ("process", "device")

REQUIRED_CUMULATIVE_COUNTERS = (
    "compile_count",
    "compile_ns",
    "fence_wait_count",
    "fence_wait_ns",
    "submit_count",
    "present_count",
    "alloc_requested_bytes",
)
OPTIONAL_CUMULATIVE_COUNTERS = (
    "bptc_transcode_count",
    "bptc_transcode_ns",
)
ALL_CUMULATIVE_COUNTERS = REQUIRED_CUMULATIVE_COUNTERS + OPTIONAL_CUMULATIVE_COUNTERS

# Match common Android logcat formats carrying a tag + message:
# - threadtime: `12-20 18:00:00.000  1000  1010 I FreePVRStats: {...}`
# - monotonic:  `1234.567890  1000  1010 I FreePVRStats: {...}`
# - brief:      `I/FreePVRStats( 1000): {...}`
# - tag:        `I/FreePVRStats: {...}`
_LOGCAT_LINE_RE = re.compile(
    r"^\s*(?:"
    r"(?:\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+|\d+\.\d+)\s+\d+\s+\d+\s+[VDIWEFA]\s+"
    r"([A-Za-z0-9_.\-]+)\s*:\s*"
    r"|"
    r"[VDIWEFA]/([A-Za-z0-9_.\-]+)(?:\(\s*\d+\))?\s*:\s*"
    r")(.*?)\s*$"
)
_LOGCAT_MONOTONIC_TS_RE = re.compile(r"^\s*(\d+)\.(\d{1,9})\s+\d+\s+\d+\s+[VDIWEFA]\s+")
_EXPLICIT_MONO_RE = re.compile(r"(?:CLOCK_MONOTONIC|mono_ns)\s*=\s*(\d+)")
_INT64_SENTINEL = (1 << 63) - 1
# Reasons that mean "not a driver row", as opposed to a driver row the parser rejected.
_NOT_A_ROW = ("wrong_tag", "empty", "log_divider")
_MAX_REJECTED_SEEN = 4096


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_strict_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _is_int_tree(val: Any) -> bool:
    if isinstance(val, dict):
        return all(_is_int_tree(v) for v in val.values())
    return _is_strict_int(val)


def _normalize_epoch(val: Any) -> str | None:
    if isinstance(val, str):
        s = val.strip()
        return s if s else None
    if _is_strict_int(val) and val >= 0:
        return str(val)
    return None


def _normalize_device_id(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, str):
        s = val.strip()
        return s if s else None
    if _is_strict_int(val) and val >= 0:
        return str(val)
    return None


def extract_logcat_json_line(raw_line: str, *, tag: str = DRIVER_STATS_TAG) -> tuple[str | None, str | None]:
    """Extract the compact JSON payload from a raw or logcat-formatted `FreePVRStats` line.

    Returns `(json_payload, None)` if matched, `(None, "wrong_tag")` if the line
    belongs to another logcat tag, or `(None, reason)` if malformed.
    """
    if not isinstance(raw_line, str):
        return None, "invalid_type"
    if "\n" in raw_line or "\r" in raw_line:
        return None, "multiline_payload"
    stripped = raw_line.strip()
    if not stripped:
        return None, "empty"
    if stripped.startswith("--------- "):
        return None, "log_divider"

    if stripped.startswith("{"):
        payload = stripped
    else:
        m = _LOGCAT_LINE_RE.match(raw_line)
        if not m:
            return None, "unrecognized_format"
        line_tag = m.group(1) or m.group(2)
        if line_tag != tag:
            return None, "wrong_tag"
        payload = m.group(3).strip()
        if not payload.startswith("{"):
            return None, "non_json_payload"

    if len(payload.encode("utf-8")) > DRIVER_STATS_MAX_BYTES:
        return None, "payload_too_large"
    return payload, None


def parse_driver_stats_line(
    raw_line: str,
    *,
    tag: str = DRIVER_STATS_TAG,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate and parse one `FreePVRStats` Schema v1 line.

    Enforces:
    - Single-line UTF-8 JSON object `<= DRIVER_STATS_MAX_BYTES` bytes.
    - `v == 1`, `seq >= 1`, `pid >= 1`, non-empty `counter_epoch`.
    - `reporter_scope` in `("process", "device")`.
    - `device_id` is `null` for `"process"` scope and non-null for `"device"` scope.
    - `mono_ns >= 0` (`CLOCK_MONOTONIC` nanoseconds).
    - Cumulative counters are non-negative integers (never booleans or floats).
    - Optional `bptc_transcode_*` and in-flight / slow-op fields validated if present.
    - Any other object whose values are all integers (at any depth) is carried through unchanged in
      `nested_counters`; the parser does not interpret it.
    """
    payload, err = extract_logcat_json_line(raw_line, tag=tag)
    if payload is None:
        return None, err

    try:
        obj = json.loads(payload)
    except ValueError:
        return None, "invalid_json"
    if not isinstance(obj, dict):
        return None, "json_not_object"

    v = obj.get("v")
    if not _is_strict_int(v) or v != DRIVER_STATS_VERSION:
        return None, "unsupported_version"

    seq = obj.get("seq")
    if not _is_strict_int(seq) or seq < 1:
        return None, "invalid_seq"

    pid = obj.get("pid")
    if not _is_strict_int(pid) or pid < 1:
        return None, "invalid_pid"

    epoch_key = _normalize_epoch(obj.get("counter_epoch"))
    if epoch_key is None:
        return None, "missing_counter_epoch"

    scope = obj.get("reporter_scope")
    if scope not in REPORTER_SCOPES:
        return None, "invalid_reporter_scope"

    raw_dev_id = obj.get("device_id")
    if scope == "process":
        if raw_dev_id is not None:
            return None, "process_scope_requires_null_device_id"
        device_id: str | None = None
    else:
        device_id = _normalize_device_id(raw_dev_id)
        if device_id is None:
            return None, "device_scope_requires_device_id"

    mono_ns = obj.get("mono_ns")
    if not _is_strict_int(mono_ns) or mono_ns < 0:
        return None, "invalid_mono_ns"

    counters: dict[str, int] = {}
    for key in REQUIRED_CUMULATIVE_COUNTERS:
        val = obj.get(key)
        if not _is_strict_int(val) or val < 0:
            return None, f"invalid_counter:{key}"
        counters[key] = int(val)

    for key in OPTIONAL_CUMULATIVE_COUNTERS:
        if key in obj and obj[key] is not None:
            val = obj[key]
            if not _is_strict_int(val) or val < 0:
                return None, f"invalid_counter:{key}"
            counters[key] = int(val)

    inflight_count: int | None = None
    if obj.get("inflight_count") is not None:
        val = obj["inflight_count"]
        if not _is_strict_int(val) or val < 0:
            return None, "invalid_inflight_count"
        inflight_count = int(val)

    oldest_op_type: str | None = None
    if obj.get("oldest_op_type") is not None:
        val = obj["oldest_op_type"]
        if not isinstance(val, str):
            return None, "invalid_oldest_op_type"
        oldest_op_type = val.strip() or None

    oldest_op_age_ms: float | None = None
    if obj.get("oldest_op_age_ms") is not None:
        val = obj["oldest_op_age_ms"]
        if not _is_strict_number(val) or float(val) < 0.0:
            return None, "invalid_oldest_op_age_ms"
        oldest_op_age_ms = float(val)

    slow_op_count: int | None = None
    if obj.get("slow_op_count") is not None:
        val = obj["slow_op_count"]
        if not _is_strict_int(val) or val < 0:
            return None, "invalid_slow_op_count"
        slow_op_count = int(val)

    max_op_ms: float | None = None
    if obj.get("max_op_ms") is not None:
        val = obj["max_op_ms"]
        if not _is_strict_number(val) or float(val) < 0.0:
            return None, "invalid_max_op_ms"
        max_op_ms = float(val)

    return (
        {
            "v": DRIVER_STATS_VERSION,
            "seq": int(seq),
            "pid": int(pid),
            "counter_epoch": epoch_key,
            "reporter_scope": scope,
            "device_id": device_id,
            "mono_ns": int(mono_ns),
            "counters": counters,
            "inflight_count": inflight_count,
            "oldest_op_type": oldest_op_type,
            "oldest_op_age_ms": oldest_op_age_ms,
            "slow_op_count": slow_op_count,
            "max_op_ms": max_op_ms,
            "nested_counters": {k: val for k, val in obj.items() if isinstance(val, dict) and _is_int_tree(val)},
            "byte_len": len(payload.encode("utf-8")),
        },
        None,
    )


def logcat_line_mono_ns(line: str) -> int | None:
    """`CLOCK_MONOTONIC` nanoseconds of one `logcat -v monotonic` line, or None."""
    m = _LOGCAT_MONOTONIC_TS_RE.match(line)
    return int(m.group(1)) * 1_000_000_000 + int(m.group(2).ljust(9, "0")) if m else None


def parse_device_monotonic_ns(text: str) -> int | None:
    """Extract a `CLOCK_MONOTONIC` timestamp in nanoseconds from device output.

    Supports:
    - `logcat -v monotonic` timestamp prefix (`<sec>.<nsec>  <pid> <tid> <lvl> ...`)
    - explicit `CLOCK_MONOTONIC=<ns>` or `mono_ns=<ns>` lines
    - `dumpsys SurfaceFlinger --latency` actual present timestamps

    Never reads `/proc/uptime` (which reports `CLOCK_BOOTTIME`).
    """
    if not text:
        return None

    best_mono: int | None = None
    for line in text.splitlines():
        m_exp = _EXPLICIT_MONO_RE.search(line)
        if m_exp:
            val = int(m_exp.group(1))
            if val >= 0:
                best_mono = val if best_mono is None else max(best_mono, val)
            continue
        val = logcat_line_mono_ns(line)
        if val is not None:
            best_mono = val if best_mono is None else max(best_mono, val)

    if best_mono is not None:
        return best_mono

    # Fallback: valid actual-present timestamps from `dumpsys SurfaceFlinger --latency`.
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) >= 2 and lines[0].isdigit():
        ts_vals: list[int] = []
        for ln in lines[1:]:
            parts = ln.split()
            if len(parts) != 3:
                continue
            if all(p.isdigit() for p in parts):
                actual = int(parts[1])
                if 0 < actual < _INT64_SENTINEL:
                    ts_vals.append(actual)
        if ts_vals:
            return max(ts_vals)

    return None


def read_session_start_mono_ns(
    adb: Any,
    *,
    timeout_s: float = 5.0,
    time_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Sample device `CLOCK_MONOTONIC` at session start and estimate RTT uncertainty.

    Explicitly avoids `/proc/uptime` because `/proc/uptime` reports `CLOCK_BOOTTIME`
    (includes suspend time) and can run hours ahead of `CLOCK_MONOTONIC`.
    """
    probes = (
        ("logcat", "-v", "monotonic", "-d", "-t", "5"),
        ("dumpsys", "SurfaceFlinger", "--latency"),
    )
    for cmd in probes:
        t0 = time_fn()
        try:
            out = adb.shell(*cmd, timeout=timeout_s)
        except Exception:
            continue
        t1 = time_fn()
        mono_ns = parse_device_monotonic_ns(out if isinstance(out, str) else "")
        if mono_ns is not None:
            rtt_ms = max(0.0, (t1 - t0) * 1000.0)
            return {
                "clock_domain": CLOCK_DOMAIN,
                "session_start_mono_ns": mono_ns,
                "clock_uncertainty_ms": round(rtt_ms / 2.0, 3),
                "source": " ".join(cmd),
            }
    return {
        "clock_domain": CLOCK_DOMAIN,
        "session_start_mono_ns": None,
        "clock_uncertainty_ms": None,
        "source": "unavailable",
    }


def compute_file_sha256(path: str | Path | None) -> str | None:
    """Compute hex SHA-256 of a local ICD/package file if readable."""
    if path is None:
        return None
    p = Path(path)
    if not p.is_file():
        return None
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_package_metadata(
    *,
    variant: str | None = None,
    icd_sha256: str | None = None,
    icd_path: str | Path | None = None,
    meta_json_path: str | Path | None = None,
    toggle_expected: str | None = None,
) -> dict[str, Any]:
    """Record installed ICD package variant and hash metadata (per D15/D22)."""
    norm_variant = (variant or "").strip().lower() or "unknown"
    if norm_variant not in ("baseline", "diagnostic", "unknown"):
        norm_variant = "unknown"

    norm_toggle = (toggle_expected or "").strip().lower() or "unknown"
    if norm_toggle not in ("off", "on", "unknown"):
        norm_toggle = "unknown"

    digest = (icd_sha256 or "").strip().lower() or None
    if digest is None and icd_path is not None:
        digest = compute_file_sha256(icd_path)

    meta_summary: dict[str, Any] | None = None
    if meta_json_path is not None:
        mp = Path(meta_json_path)
        if mp.is_file():
            try:
                loaded = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta_summary = {
                        k: loaded[k]
                        for k in ("name", "version", "variant", "driver", "sha256")
                        if k in loaded
                    }
                    if norm_variant == "unknown" and isinstance(loaded.get("variant"), str):
                        cand = loaded["variant"].strip().lower()
                        if cand in ("baseline", "diagnostic"):
                            norm_variant = cand
                    if digest is None and isinstance(loaded.get("sha256"), str):
                        digest = loaded["sha256"].strip().lower() or None
            except (OSError, ValueError):
                meta_summary = None

    return {
        "variant": norm_variant,
        "icd_sha256": digest,
        "toggle_expected": norm_toggle,
        "meta": meta_summary,
    }


def _lineage_key_str(lineage: tuple[int, str, str | None]) -> str:
    pid, scope, dev_id = lineage
    dev_part = dev_id if dev_id is not None else "null"
    return f"{pid}:{scope}:{dev_part}"


@dataclass
class _LineageState:
    pid: int
    reporter_scope: str
    device_id: str | None
    active_epoch: str
    retired_epochs: set[str] = field(default_factory=set)
    last_seq: int = 0
    last_mono_ns: int = 0
    last_counters: dict[str, int] = field(default_factory=dict)
    last_deltas: dict[str, int | None] | None = None
    last_rates: dict[str, float | None] | None = None
    last_elapsed_s: float | None = None
    last_delta_basis: str = "mid_epoch_baseline"
    attach_mode: str = "mid_epoch_attach"
    last_record: dict[str, Any] = field(default_factory=dict)
    last_seen_host_mono_s: float | None = None
    accepted_count: int = 0
    epoch_changes: int = 0
    sequence_gaps: int = 0
    last_gap_count: int = 0
    duplicate_count: int = 0
    out_of_order_count: int = 0
    retired_epoch_drops: int = 0
    counter_regressions: int = 0


class DriverStatsCorrelator:
    """Stateful correlator for `FreePVRStats` streams keyed by `(pid, reporter_scope, device_id)`."""

    def __init__(
        self,
        *,
        session_start_mono_ns: int | None = None,
        clock_uncertainty_ms: float | None = None,
        pre_session_tolerance_ns: int = 0,
        stale_ms: float = DEFAULT_STREAM_STALE_MS,
        tag: str = DRIVER_STATS_TAG,
    ) -> None:
        self.session_start_mono_ns = session_start_mono_ns
        self.clock_uncertainty_ms = clock_uncertainty_ms
        self.pre_session_tolerance_ns = max(0, int(pre_session_tolerance_ns))
        self.stale_ms = max(0.0, float(stale_ms))
        self.tag = tag
        self._lineages: dict[tuple[int, str, str | None], _LineageState] = {}
        self.parse_errors: dict[str, int] = {}
        self.rejected_rows: int = 0
        self._rejected_seen: dict[str, None] = {}
        self.pre_session_drops: int = 0
        self.retired_epoch_drops: int = 0
        self.duplicate_drops: int = 0
        self.out_of_order_drops: int = 0
        self.total_sequence_gaps: int = 0
        self.total_accepted: int = 0

    def _count_rejected(self, raw_line: str, reason: str) -> None:
        """Count one rejected driver row once, even though polling re-reads the same log tail."""
        key = str(raw_line)
        if reason in _NOT_A_ROW or key in self._rejected_seen:
            return
        line_ns = logcat_line_mono_ns(key)
        if line_ns is not None and self.session_start_mono_ns is not None and line_ns < self.session_start_mono_ns:
            return
        self._rejected_seen[key] = None
        if len(self._rejected_seen) > _MAX_REJECTED_SEEN:
            del self._rejected_seen[next(iter(self._rejected_seen))]
        self.rejected_rows += 1
        self.parse_errors[reason] = self.parse_errors.get(reason, 0) + 1

    def ingest_line(
        self,
        raw_line: str,
        *,
        host_mono_s: float | None = None,
    ) -> dict[str, Any]:
        """Parse and correlate one raw or logcat-formatted line."""
        parsed, err = parse_driver_stats_line(raw_line, tag=self.tag)
        if parsed is None:
            reason = err or "parse_error"
            self._count_rejected(raw_line, reason)
            return {"accepted": False, "reason": reason}
        return self.ingest_record(parsed, host_mono_s=host_mono_s)

    def ingest_record(
        self,
        rec: Mapping[str, Any],
        *,
        host_mono_s: float | None = None,
    ) -> dict[str, Any]:
        """Correlate one already-validated `FreePVRStats` record dict."""
        pid = int(rec["pid"])
        scope = str(rec["reporter_scope"])
        dev_id = rec["device_id"]
        epoch = str(rec["counter_epoch"])
        seq = int(rec["seq"])
        mono_ns = int(rec["mono_ns"])
        counters = {k: int(v) for k, v in rec["counters"].items()}

        # Pre-session rejection in CLOCK_MONOTONIC domain.
        if self.session_start_mono_ns is not None:
            cutoff = self.session_start_mono_ns - self.pre_session_tolerance_ns
            if mono_ns < cutoff:
                self.pre_session_drops += 1
                return {
                    "accepted": False,
                    "reason": "pre_session",
                    "lineage": _lineage_key_str((pid, scope, dev_id)),
                    "counter_epoch": epoch,
                    "seq": seq,
                    "mono_ns": mono_ns,
                }

        lineage = (pid, scope, dev_id)
        lineage_id = _lineage_key_str(lineage)
        state = self._lineages.get(lineage)

        if state is None:
            # First record seen for this (pid, reporter_scope, device_id) lineage.
            attach_mode = "epoch_start" if seq == 1 else "mid_epoch_attach"
            if seq == 1:
                deltas: dict[str, int | None] = {k: v for k, v in counters.items()}
                delta_basis = "zero_origin"
            else:
                deltas = {k: 0 for k in counters}
                delta_basis = "mid_epoch_baseline"
            state = _LineageState(
                pid=pid,
                reporter_scope=scope,
                device_id=dev_id,
                active_epoch=epoch,
                last_seq=seq,
                last_mono_ns=mono_ns,
                last_counters=dict(counters),
                last_deltas=deltas,
                last_rates=None,
                last_elapsed_s=None,
                last_delta_basis=delta_basis,
                attach_mode=attach_mode,
                last_record=dict(rec),
                last_seen_host_mono_s=host_mono_s,
                accepted_count=1,
            )
            self._lineages[lineage] = state
            self.total_accepted += 1
            return {
                "accepted": True,
                "lineage": lineage_id,
                "lineage_tuple": lineage,
                "counter_epoch": epoch,
                "epoch_changed": False,
                "retired_epoch": None,
                "attach_mode": attach_mode,
                "delta_basis": delta_basis,
                "gap_detected": False,
                "gap_count": 0,
                "counter_regression": False,
                "elapsed_s": None,
                "deltas": dict(deltas),
                "rates": None,
                "seq": seq,
                "mono_ns": mono_ns,
            }

        # Drop delayed records belonging to any previously retired epoch in this lineage.
        if epoch in state.retired_epochs:
            state.retired_epoch_drops += 1
            self.retired_epoch_drops += 1
            return {
                "accepted": False,
                "reason": "retired_epoch",
                "lineage": lineage_id,
                "counter_epoch": epoch,
                "seq": seq,
                "mono_ns": mono_ns,
            }

        # Epoch change within the same lineage (e.g. reporter restart or PID reuse).
        if epoch != state.active_epoch:
            prev_epoch = state.active_epoch
            state.retired_epochs.add(prev_epoch)
            state.active_epoch = epoch
            state.epoch_changes += 1
            state.last_seq = seq
            state.last_mono_ns = mono_ns
            state.last_counters = dict(counters)
            state.last_record = dict(rec)
            state.last_seen_host_mono_s = host_mono_s
            state.accepted_count += 1
            state.last_gap_count = 0

            attach_mode = "epoch_start" if seq == 1 else "mid_epoch_attach"
            state.attach_mode = attach_mode
            if seq == 1:
                deltas = {k: v for k, v in counters.items()}
                delta_basis = "zero_origin"
            else:
                deltas = {k: 0 for k in counters}
                delta_basis = "mid_epoch_baseline"
            state.last_deltas = deltas
            state.last_rates = None
            state.last_elapsed_s = None
            state.last_delta_basis = delta_basis
            self.total_accepted += 1
            return {
                "accepted": True,
                "lineage": lineage_id,
                "lineage_tuple": lineage,
                "counter_epoch": epoch,
                "epoch_changed": True,
                "retired_epoch": prev_epoch,
                "attach_mode": attach_mode,
                "delta_basis": delta_basis,
                "gap_detected": False,
                "gap_count": 0,
                "counter_regression": False,
                "elapsed_s": None,
                "deltas": dict(deltas),
                "rates": None,
                "seq": seq,
                "mono_ns": mono_ns,
            }

        # Same active epoch: check duplicate or out-of-order seq / monotonic timestamp.
        if seq == state.last_seq:
            state.duplicate_count += 1
            self.duplicate_drops += 1
            return {
                "accepted": False,
                "reason": "duplicate",
                "lineage": lineage_id,
                "counter_epoch": epoch,
                "seq": seq,
                "mono_ns": mono_ns,
            }
        if seq < state.last_seq or mono_ns < state.last_mono_ns:
            state.out_of_order_count += 1
            self.out_of_order_drops += 1
            return {
                "accepted": False,
                "reason": "out_of_order",
                "lineage": lineage_id,
                "counter_epoch": epoch,
                "seq": seq,
                "mono_ns": mono_ns,
            }

        gap_count = seq - state.last_seq - 1
        gap_detected = gap_count > 0
        if gap_detected:
            state.sequence_gaps += gap_count
            self.total_sequence_gaps += gap_count
        state.last_gap_count = gap_count

        elapsed_ns = mono_ns - state.last_mono_ns
        elapsed_s = (elapsed_ns / 1e9) if elapsed_ns > 0 else None

        deltas = {}
        rates: dict[str, float | None] = {}
        regressed = False
        for key, curr in counters.items():
            prev = state.last_counters.get(key)
            if prev is None:
                # Counter newly appeared mid-epoch: no prior baseline.
                deltas[key] = None
                rates[key] = None
                continue
            diff = curr - prev
            if diff < 0:
                regressed = True
                deltas[key] = None
                rates[key] = None
                continue
            deltas[key] = diff
            if elapsed_s is not None and elapsed_s > 0:
                rates[key] = round(diff / elapsed_s, 3)
            else:
                rates[key] = None

        if regressed:
            state.counter_regressions += 1

        state.last_seq = seq
        state.last_mono_ns = mono_ns
        state.last_counters = dict(counters)
        state.last_deltas = deltas
        state.last_rates = rates
        state.last_elapsed_s = round(elapsed_s, 6) if elapsed_s is not None else None
        state.last_delta_basis = "counter_regression" if regressed else "elapsed_interval"
        state.last_record = dict(rec)
        state.last_seen_host_mono_s = host_mono_s
        state.accepted_count += 1
        self.total_accepted += 1

        return {
            "accepted": True,
            "lineage": lineage_id,
            "lineage_tuple": lineage,
            "counter_epoch": epoch,
            "epoch_changed": False,
            "retired_epoch": None,
            "attach_mode": state.attach_mode,
            "delta_basis": state.last_delta_basis,
            "gap_detected": gap_detected,
            "gap_count": gap_count,
            "counter_regression": regressed,
            "elapsed_s": state.last_elapsed_s,
            "deltas": dict(deltas),
            "rates": dict(rates),
            "seq": seq,
            "mono_ns": mono_ns,
        }

    def ingest_lines(
        self,
        lines: Iterable[str],
        *,
        host_mono_s: float | None = None,
    ) -> list[dict[str, Any]]:
        return [self.ingest_line(ln, host_mono_s=host_mono_s) for ln in lines]

    def snapshot(
        self,
        *,
        now_mono_ns: int | None = None,
        now_host_mono_s: float | None = None,
        stale_ms: float | None = None,
    ) -> dict[str, Any]:
        """Build a point-in-time snapshot of all correlated driver telemetry lineages.

        Stale streams are marked `status="unavailable"` with `stale=True` (never zeroed).
        When no stream has been observed, returns `status="unavailable", reason="absent"`.
        """
        threshold_ms = self.stale_ms if stale_ms is None else max(0.0, float(stale_ms))
        dropped_summary = {
            "pre_session": self.pre_session_drops,
            "retired_epoch": self.retired_epoch_drops,
            "duplicate": self.duplicate_drops,
            "out_of_order": self.out_of_order_drops,
            "sequence_gaps": self.total_sequence_gaps,
            "rejected_rows": self.rejected_rows,
            "parse_errors": dict(self.parse_errors),
        }

        if not self._lineages:
            return {
                "schema": DRIVER_STATS_SCHEMA,
                "tag": self.tag,
                "clock_domain": CLOCK_DOMAIN,
                "session_start_mono_ns": self.session_start_mono_ns,
                "clock_uncertainty_ms": self.clock_uncertainty_ms,
                "status": "unavailable",
                "reason": "all_rows_rejected" if self.rejected_rows else "absent",
                "streams": [],
                "dropped": dropped_summary,
                "note": (
                    "driver rows were present but every one was rejected; see dropped.parse_errors"
                    if self.rejected_rows
                    else "absent driver tag means telemetry unavailable, not a driver hang"
                ),
            }

        streams: list[dict[str, Any]] = []
        any_available = False
        for lineage in sorted(self._lineages.keys(), key=lambda t: (t[0], t[1], t[2] or "")):
            st = self._lineages[lineage]
            age_ms: float | None = None
            if now_mono_ns is not None:
                age_ms = round((now_mono_ns - st.last_mono_ns) / 1e6, 3)
            elif now_host_mono_s is not None and st.last_seen_host_mono_s is not None:
                age_ms = round((now_host_mono_s - st.last_seen_host_mono_s) * 1000.0, 3)

            stale = age_ms is not None and age_ms > threshold_ms
            stream_status = "unavailable" if stale else "available"
            if not stale:
                any_available = True

            rec = st.last_record
            streams.append(
                {
                    "lineage": _lineage_key_str(lineage),
                    "pid": st.pid,
                    "reporter_scope": st.reporter_scope,
                    "device_id": st.device_id,
                    "counter_epoch": st.active_epoch,
                    "retired_epochs": sorted(st.retired_epochs),
                    "attach_mode": st.attach_mode,
                    "status": stream_status,
                    "stale": stale,
                    "stale_reason": "heartbeat_stale" if stale else None,
                    "age_ms": age_ms,
                    "seq": st.last_seq,
                    "mono_ns": st.last_mono_ns,
                    "accepted_count": st.accepted_count,
                    "epoch_changes": st.epoch_changes,
                    "sequence_gaps": st.sequence_gaps,
                    "last_gap_count": st.last_gap_count,
                    "duplicate_count": st.duplicate_count,
                    "out_of_order_count": st.out_of_order_count,
                    "retired_epoch_drops": st.retired_epoch_drops,
                    "counter_regressions": st.counter_regressions,
                    "elapsed_s": st.last_elapsed_s,
                    "delta_basis": st.last_delta_basis,
                    "counters": dict(st.last_counters) if not stale else None,
                    "nested_counters": (rec.get("nested_counters") or {}) if not stale else None,
                    "deltas": dict(st.last_deltas) if (not stale and st.last_deltas is not None) else None,
                    "rates": dict(st.last_rates) if (not stale and st.last_rates is not None) else None,
                    "inflight": (
                        {
                            "inflight_count": rec.get("inflight_count"),
                            "oldest_op_type": rec.get("oldest_op_type"),
                            "oldest_op_age_ms": rec.get("oldest_op_age_ms"),
                            "slow_op_count": rec.get("slow_op_count"),
                            "max_op_ms": rec.get("max_op_ms"),
                        }
                        if not stale
                        else None
                    ),
                }
            )

        return {
            "schema": DRIVER_STATS_SCHEMA,
            "tag": self.tag,
            "clock_domain": CLOCK_DOMAIN,
            "session_start_mono_ns": self.session_start_mono_ns,
            "clock_uncertainty_ms": self.clock_uncertainty_ms,
            "status": "available" if any_available else "unavailable",
            "reason": None if any_available else "all_streams_stale",
            "streams": streams,
            "dropped": dropped_summary,
            "note": (
                None
                if any_available
                else "missing heartbeat means telemetry was lost or stale, not that the driver hung"
            ),
        }
