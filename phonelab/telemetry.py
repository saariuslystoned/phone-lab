"""Host-side GPU presentation cadence telemetry, auto-layer discovery, and stall watchdog."""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import re
import shlex
import signal
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Sequence

from .adb import PNG_SIGNATURE
from .driver_stats import (
    CLOCK_DOMAIN,
    DRIVER_STATS_TAG,
    DriverStatsCorrelator,
    build_package_metadata,
    logcat_line_mono_ns,
    read_session_start_mono_ns,
)
from .faults import (
    LOGCAT_FAULT_BUFFERS,
    FaultsError,
    find_process_exit_ns,
    is_env_dump_line,
    load_signature_tables,
)
from .staging import check_maps
from .vitals import (
    _INT64_SENTINEL,
    _SHELL_META_RE,
    _add_optional_flag,
    _combine_thermals,
    _parse_int,
    _percentile,
    append_jsonl,
    parse_meminfo,
    redact_obj,
    redact_text,
)

TIMELINE_SCHEMA = "phonelab.telemetry.v1"
INCIDENT_SCHEMA = "phonelab.telemetry.incident.v1"

DEFAULT_RING_DEPTH = 127
DEFAULT_INTERVAL_S = 1.0
DEFAULT_STALL_SEC = 15.0
DEFAULT_STALL_FOLLOWUP_SEC = 60.0
DEFAULT_CMD_TIMEOUT_S = 5.0
DEFAULT_SCREENSHOT_TIMEOUT_S = 8.0
DEFAULT_THREAD_DELTA_WINDOW_S = 1.0
DEFAULT_PRECEDING_WINDOW = 30
_MAX_DISCOVERY_CANDIDATES = 8
_MAX_TIMELINE_THREADS = 16
_MAX_RAW_LATENCY_CHARS = 16_384
_FAULT_SCAN_TAIL_LINES = 2000
_FAULT_BURST_NS = 1_000_000_000

LAYER_STATUSES = ("active", "manual", "ambiguous", "unavailable")
HEURISTIC_HINTS = (
    "hot_threads",
    "all_threads_idle",
    "memory_pressure",
    "process_not_visible",
    "indeterminate",
)

_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$")
_ACTIVITY_RESUMED_RE = re.compile(
    r"(?:topResumedActivity|mResumedActivity|ResumedActivity)\s*[:=]\s*ActivityRecord\{[^\n}]*?\s([A-Za-z][A-Za-z0-9_.]*)/([^\s}]+)"
)
_WINDOW_FOCUS_RE = re.compile(
    r"(?:mCurrentFocus|mFocusedApp)\s*=\s*(?:Window|ActivityRecord)\{[^\n}]*?\s([A-Za-z][A-Za-z0-9_.]*)/([^\s}]+)"
)
_IGNORED_LAYER_PREFIXES = (
    "Background for ",
    "Background#",
    "Bounds for ",
    "Letterbox ",
    "Splash Screen ",
    "SnapshotStartingWindow ",
)
_REQUESTED_LAYER_STATE_RE = re.compile(
    r"^RequestedLayerState\{(?P<name>.+?)(?:\s+(?:parentId|relativeParentId|z|layerStack|flags|mirror|displayId|uid|pid)=[^}]*)?\}$"
)
_ANDROID_USER_RE = re.compile(r"^u(\d+)_a(\d+)$")
_DUMPSYS_PKG_UID_RE = re.compile(r"\b(?:userId|appId)\s*=\s*(\d+)\b")
_DRIVER_LOG_RE = re.compile(
    r"(?:\b(?:vulkan|vk_error|adreno|kgsl|mali|powervr|pvr_k|rgx|surfaceflinger|"
    r"bufferqueue|hwui|renderthread|graphicsstats|gralloc|hwcomposer|fence|gpu)\b)",
    re.I,
)
_PS_TIME_RE = re.compile(r"^(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)$")


class TelemetryError(Exception):
    """Telemetry configuration or execution error."""


def _utc_iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat(timespec="seconds")


def _run_shell(adb: Any, *args: str, timeout: float = DEFAULT_CMD_TIMEOUT_S) -> tuple[bool, str, str | None]:
    """Run an ADB shell command with bounded timeout; never raise."""
    try:
        out = adb.shell(*args, timeout=timeout)
        return True, (out if isinstance(out, str) else ""), None
    except Exception as exc:
        return False, "", redact_text(str(exc), adb)


def _validate_package(package: str | None, adb: Any = None) -> str | None:
    if package is None:
        return None
    pkg = package.strip()
    if not pkg:
        return None
    if _SHELL_META_RE.search(pkg) or not _PACKAGE_RE.match(pkg):
        raise TelemetryError(f"invalid package name: {redact_text(pkg, adb)}")
    return pkg


def _bundle_filename(threshold_s: float) -> str:
    val = float(threshold_s)
    if val.is_integer():
        return f"bundle-{int(val)}s.json"
    return f"bundle-{val:g}s.json"


def _make_episode_id(counter: int, wall_time_s: float) -> str:
    stamp = dt.datetime.fromtimestamp(wall_time_s, tz=dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"ep-{counter:04d}-{stamp}"


# ---------------------------------------------------------------------------
# Pure parsers: foreground package, screen state, SurfaceFlinger layers/frames
# ---------------------------------------------------------------------------


def parse_foreground_package(activity_text: str = "", window_text: str = "") -> str | None:
    """Extract the foreground Android package from `dumpsys activity activities` or `dumpsys window`."""
    for text, pattern in ((activity_text, _ACTIVITY_RESUMED_RE), (window_text, _WINDOW_FOCUS_RE)):
        if not text:
            continue
        for match in pattern.finditer(text):
            pkg = match.group(1).strip()
            if _PACKAGE_RE.match(pkg):
                return pkg
    return None


def parse_screen_state(text: str) -> str:
    """Parse display/wakefulness state from `dumpsys power`, `dumpsys display`, or `dumpsys window`.

    Returns `"on"`, `"off"`, or `"unknown"`.
    """
    if not text:
        return "unknown"

    m_disp_power = re.search(r"Display Power:\s*state=([A-Za-z_]+)", text)
    if m_disp_power:
        state = m_disp_power.group(1).upper()
        if state == "ON":
            return "on"
        if state in ("OFF", "DOZE", "DOZE_SUSPEND", "ON_SUSPEND"):
            return "off"

    m_screen_state = re.search(r"\bmScreenState\s*=\s*([A-Za-z_]+)", text)
    if m_screen_state:
        state = m_screen_state.group(1).upper()
        if state == "ON":
            return "on"
        if state in ("OFF", "DOZE", "DOZE_SUSPEND"):
            return "off"

    m_wake = re.search(r"\bmWakefulness\s*=\s*([A-Za-z]+)", text)
    if m_wake:
        wake = m_wake.group(1).lower()
        if wake == "awake":
            return "on"
        if wake in ("asleep", "dozing", "dreaming"):
            return "off"

    m_full = re.search(r"\bmScreenOnFully\s*=\s*(true|false)\b", text, re.I)
    if m_full:
        return "on" if m_full.group(1).lower() == "true" else "off"

    m_awake = re.search(r"\bmAwake\s*=\s*(true|false)\b", text, re.I)
    if m_awake:
        return "on" if m_awake.group(1).lower() == "true" else "off"

    return "unknown"


def _normalize_layer_name(raw: str) -> str:
    """Strip optional `RequestedLayerState{...}` metadata wrapper from a SurfaceFlinger layer line."""
    name = raw.strip()
    match = _REQUESTED_LAYER_STATE_RE.match(name)
    if match:
        return match.group("name").strip()
    return name


def _is_blast_layer(name: str) -> bool:
    return "blast" in name.lower()


def _select_advancing_candidate(advancing: Sequence[tuple[str, str]]) -> tuple[str, str] | None:
    """Select the unique advancing layer, preferring `(BLAST)` layers over non-BLAST wrappers.

    Returns `None` when no layer advanced or when two distinct `(BLAST)` layers both advance.
    """
    if len(advancing) == 1:
        return advancing[0]
    if len(advancing) > 1:
        blast_adv = [item for item in advancing if _is_blast_layer(item[0])]
        if len(blast_adv) == 1:
            return blast_adv[0]
    return None


def parse_surfaceflinger_list(text: str) -> list[str]:
    """Parse `dumpsys SurfaceFlinger --list` into non-empty normalized layer names."""
    out: list[str] = []
    for ln in text.splitlines():
        name = _normalize_layer_name(ln)
        if name:
            out.append(name)
    return out


def filter_surface_candidates(layers: Sequence[str], package: str | None) -> list[str]:
    """Filter SurfaceFlinger layers to `SurfaceView` / `BLAST` candidates belonging to `package`.

    Backdrop/helper layers (`Background for ...`, `Background#...`, `Bounds for ...`, etc.) are
    excluded. BLAST buffer layers are ordered ahead of non-BLAST container layers while preserving
    relative order within each group.
    """
    if not package:
        return []
    pkg_re = re.compile(rf"(?<![A-Za-z0-9_.]){re.escape(package)}(?![A-Za-z0-9_.])")
    blast: list[str] = []
    other: list[str] = []
    seen: set[str] = set()
    for raw in layers:
        name = _normalize_layer_name(raw)
        if not name or name in seen:
            continue
        if any(name.startswith(pref) for pref in _IGNORED_LAYER_PREFIXES):
            continue
        if not pkg_re.search(name):
            continue
        low = name.lower()
        is_blast = "blast" in low
        is_sv = "surfaceview" in low
        if not (is_blast or is_sv):
            continue
        seen.add(name)
        if is_blast:
            blast.append(name)
        else:
            other.append(name)
    return blast + other


def parse_surfaceflinger_frames(text: str) -> dict[str, Any]:
    """Parse `dumpsys SurfaceFlinger --latency [layer]` into validated present timestamps.

    Rejects zero, negative, pending, and `INT64_MAX` sentinel values.
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return {
            "readable": False,
            "refresh_period_ns": None,
            "refresh_hz": None,
            "timestamps_ns": [],
            "rejected_frames": 0,
        }

    refresh_period_ns = _parse_int(lines[0])
    if refresh_period_ns is None or refresh_period_ns <= 0:
        return {
            "readable": False,
            "refresh_period_ns": None,
            "refresh_hz": None,
            "timestamps_ns": [],
            "rejected_frames": 0,
        }

    valid_ts: list[int] = []
    rejected = 0
    for ln in lines[1:]:
        parts = ln.split()
        if len(parts) != 3:
            rejected += 1
            continue
        desired = _parse_int(parts[0])
        actual = _parse_int(parts[1])
        ready = _parse_int(parts[2])
        if desired is None or actual is None or ready is None:
            rejected += 1
            continue
        if (
            actual <= 0
            or actual >= _INT64_SENTINEL
            or desired < 0
            or desired >= _INT64_SENTINEL
            or ready < 0
            or ready >= _INT64_SENTINEL
        ):
            rejected += 1
            continue
        valid_ts.append(actual)

    unique_sorted = sorted(set(valid_ts))
    return {
        "readable": True,
        "refresh_period_ns": refresh_period_ns,
        "refresh_hz": round(1e9 / refresh_period_ns, 2),
        "timestamps_ns": unique_sorted,
        "rejected_frames": rejected,
    }


def compute_poll_interval_s(
    refresh_hz: float | None,
    *,
    ring_depth: int = DEFAULT_RING_DEPTH,
    emit_interval_s: float = DEFAULT_INTERVAL_S,
    safety_factor: float = 0.35,
    min_poll_s: float = 0.1,
) -> float:
    """Derive acquisition poll interval from panel refresh rate and ring depth.

    Keeps the acquisition cadence well below the 127-frame ring wrap window so high-refresh
    panels (90/120+ Hz) do not lose frames between polls, while capping at `emit_interval_s`.
    """
    cap = max(min_poll_s, float(emit_interval_s))
    if refresh_hz is None or refresh_hz <= 0:
        return round(min(cap, 0.5), 4)
    depth = max(1, int(ring_depth))
    raw = (depth / float(refresh_hz)) * float(safety_factor)
    return round(max(min_poll_s, min(cap, raw)), 4)


# ---------------------------------------------------------------------------
# Process and per-thread CPU / RSS parsers
# ---------------------------------------------------------------------------


def _parse_ps_time_to_ticks(val: str) -> int | None:
    """Parse `ps` TIME strings (`HH:MM:SS`, `MM:SS`, `D-HH:MM:SS`, `MM:SS.cc`) to 100 Hz ticks."""
    s = val.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    m = _PS_TIME_RE.match(s)
    if not m:
        return None
    days = int(m.group(1)) if m.group(1) else 0
    hours = int(m.group(2)) if m.group(2) else 0
    minutes = int(m.group(3))
    seconds = float(m.group(4))
    total_s = days * 86400.0 + hours * 3600.0 + minutes * 60.0 + seconds
    return int(round(total_s * 100.0))


def _normalize_app_uid(val: str | int | None) -> int | None:
    """Normalize a numeric UID or Android `u<user>_a<app>` name to a numeric app UID.

    Returns `None` for root/system/shell and other non-app UIDs (`uid % 100000 < 10000`)
    so UID-based expansion never pulls in unrelated OS daemons.
    """
    if val is None:
        return None
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 0 and (val % 100000) >= 10000 else None
    s = str(val).strip()
    if not s:
        return None
    if s.isdigit():
        uid = int(s)
        return uid if (uid % 100000) >= 10000 else None
    match = _ANDROID_USER_RE.match(s)
    if match:
        user_id = int(match.group(1))
        app_offset = int(match.group(2))
        return user_id * 100000 + 10000 + app_offset
    return None


def parse_package_uid(dumpsys_package_text: str) -> int | None:
    """Extract the numeric Android app UID from `dumpsys package <pkg>` output."""
    if not dumpsys_package_text:
        return None
    for match in _DUMPSYS_PKG_UID_RE.finditer(dumpsys_package_text):
        uid = _normalize_app_uid(match.group(1))
        if uid is not None:
            return uid
    return None


def _ps_has_uid_columns(text: str) -> bool:
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            continue
        header = {tok.upper() for tok in s.split()}
        return "UID" in header or "USER" in header
    return False


def parse_ps_processes(
    text: str,
    package: str | None,
    *,
    target_uid: int | str | None = None,
) -> dict[str, Any]:
    """Parse `ps -A -o PID,PPID,UID,USER,RSS,NAME,ARGS` (or similar) for `package` and related processes.

    Matches wrapper processes by package name, PPID descendants, and (when an app UID is known
    from `target_uid` or a matching wrapper row's `UID`/`USER`) all processes sharing that app UID
    so re-parented Wine/Box64 guest processes (e.g. `*.exe`) are captured and attributed separately.
    """
    unavailable = {
        "status": "unavailable",
        "pids": None,
        "wrapper_pids": None,
        "child_pids": None,
        "app_uid": None,
        "process_count": None,
        "rss_kb": None,
        "processes": None,
    }
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        return dict(unavailable)

    header = [tok.upper() for tok in lines[0].split()]
    try:
        idx_pid = header.index("PID")
    except ValueError:
        return dict(unavailable)
    idx_ppid = header.index("PPID") if "PPID" in header else None
    idx_uid = header.index("UID") if "UID" in header else None
    idx_user = header.index("USER") if "USER" in header else None
    idx_rss = header.index("RSS") if "RSS" in header else None
    idx_name = next((header.index(k) for k in ("NAME", "COMM", "CMD", "COMMAND") if k in header), None)
    idx_args = next((header.index(k) for k in ("ARGS", "CMDLINE") if k in header), None)

    if not package:
        return dict(unavailable)

    all_procs: dict[int, dict[str, Any]] = {}
    children_by_ppid: dict[int, list[int]] = {}
    wrapper_pids: list[int] = []
    pids_by_uid: dict[int, list[int]] = {}
    resolved_uid = _normalize_app_uid(target_uid)

    max_fixed = max(
        i for i in (idx_pid, idx_ppid, idx_uid, idx_user, idx_rss, idx_name, idx_args) if i is not None
    )

    for ln in lines[1:]:
        parts = ln.split(None, max_fixed)
        if len(parts) <= idx_pid:
            continue
        pid = _parse_int(parts[idx_pid])
        if pid is None or pid <= 0:
            continue
        ppid = _parse_int(parts[idx_ppid]) if (idx_ppid is not None and idx_ppid < len(parts)) else None
        raw_uid = parts[idx_uid] if (idx_uid is not None and idx_uid < len(parts)) else None
        raw_user = parts[idx_user] if (idx_user is not None and idx_user < len(parts)) else None
        row_uid = _normalize_app_uid(raw_uid)
        if row_uid is None:
            row_uid = _normalize_app_uid(raw_user)
        rss = _parse_int(parts[idx_rss]) if (idx_rss is not None and idx_rss < len(parts)) else None
        name = parts[idx_name] if (idx_name is not None and idx_name < len(parts)) else ""
        args_str = parts[idx_args] if (idx_args is not None and idx_args < len(parts)) else name

        # When ARGS is not present and NAME is last, args_str captures any trailing tokens.
        proc_entry: dict[str, Any] = {
            "pid": pid,
            "ppid": ppid,
            "uid": row_uid,
            "user": raw_user,
            "rss_kb": rss,
            "name": name,
            "args": args_str,
        }
        all_procs[pid] = proc_entry
        if ppid is not None and ppid > 0:
            children_by_ppid.setdefault(ppid, []).append(pid)
        if row_uid is not None:
            pids_by_uid.setdefault(row_uid, []).append(pid)

        first_arg = args_str.split()[0] if args_str.strip() else ""
        matched = (
            name == package
            or name.startswith(package + ":")
            or first_arg == package
            or first_arg.startswith(package + ":")
        )
        if matched:
            wrapper_pids.append(pid)
            if resolved_uid is None and row_uid is not None:
                resolved_uid = row_uid

    wrapper_pid_set = set(wrapper_pids)
    matched_pids: list[int] = []
    seen_pids: set[int] = set()
    queue = deque(wrapper_pids)
    while queue:
        pid = queue.popleft()
        if pid in seen_pids:
            continue
        seen_pids.add(pid)
        matched_pids.append(pid)
        for child_pid in children_by_ppid.get(pid, ()):
            if child_pid not in seen_pids:
                queue.append(child_pid)

    if resolved_uid is not None:
        for uid_pid in pids_by_uid.get(resolved_uid, ()):
            if uid_pid not in seen_pids:
                seen_pids.add(uid_pid)
                matched_pids.append(uid_pid)

    matched_pids.sort()
    wrapper_pids_sorted = sorted(wrapper_pid_set)
    child_pids_sorted = [p for p in matched_pids if p not in wrapper_pid_set]
    matched_procs: list[dict[str, Any]] = []
    for p in matched_pids:
        entry = dict(all_procs[p])
        entry["role"] = "wrapper" if p in wrapper_pid_set else "child"
        matched_procs.append(entry)
    rss_vals = [p["rss_kb"] for p in matched_procs if isinstance(p.get("rss_kb"), int)]
    rss_kb = sum(rss_vals) if rss_vals else None

    return {
        "status": "available",
        "pids": matched_pids,
        "wrapper_pids": wrapper_pids_sorted,
        "child_pids": child_pids_sorted,
        "app_uid": resolved_uid,
        "process_count": len(matched_pids),
        "rss_kb": rss_kb,
        "processes": matched_procs,
    }


def parse_ps_threads(text: str, target_pids: set[int] | None = None) -> list[dict[str, Any]]:
    """Parse `ps -T` thread rows into normalized thread CPU tick entries."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        return []

    header = [tok.upper() for tok in lines[0].split()]
    idx_pid = header.index("PID") if "PID" in header else None
    idx_tid = next((header.index(k) for k in ("TID", "SPID", "LWP") if k in header), None)
    if idx_pid is None or idx_tid is None:
        return []

    idx_state = next((header.index(k) for k in ("S", "STAT", "STATE") if k in header), None)
    idx_time = next((header.index(k) for k in ("TIME", "CPUTIME", "CPU_TIME") if k in header), None)
    idx_utime = header.index("UTIME") if "UTIME" in header else None
    idx_stime = header.index("STIME") if "STIME" in header else None
    idx_name = next((header.index(k) for k in ("TNAME", "NAME", "CMD", "COMMAND", "COMM", "ARGS") if k in header), None)

    fixed_indices = [i for i in (idx_pid, idx_tid, idx_state, idx_time, idx_utime, idx_stime, idx_name) if i is not None]
    max_fixed = max(fixed_indices)

    threads: list[dict[str, Any]] = []
    for ln in lines[1:]:
        parts = ln.split(None, max_fixed)
        if len(parts) <= max(idx_pid, idx_tid):
            continue
        pid = _parse_int(parts[idx_pid])
        tid = _parse_int(parts[idx_tid])
        if pid is None or tid is None:
            continue
        if target_pids is not None and pid not in target_pids:
            continue

        ticks: int | None = None
        if idx_utime is not None and idx_utime < len(parts):
            u = _parse_int(parts[idx_utime])
            s = _parse_int(parts[idx_stime]) if (idx_stime is not None and idx_stime < len(parts)) else 0
            if u is not None and s is not None:
                ticks = u + s
        if ticks is None and idx_time is not None and idx_time < len(parts):
            ticks = _parse_ps_time_to_ticks(parts[idx_time])

        state = parts[idx_state] if (idx_state is not None and idx_state < len(parts)) else None
        name = parts[idx_name].strip() if (idx_name is not None and idx_name < len(parts)) else ""

        threads.append(
            {
                "pid": pid,
                "tid": tid,
                "name": name or f"tid-{tid}",
                "state": state,
                "cpu_ticks": ticks,
            }
        )
    return threads


def compute_thread_deltas(
    before: Sequence[dict[str, Any]],
    after: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compute per-thread CPU tick deltas between two `ps -T` samples."""
    prev_map: dict[tuple[int, int], int] = {}
    for item in before:
        if isinstance(item.get("cpu_ticks"), int):
            prev_map[(int(item["pid"]), int(item["tid"]))] = int(item["cpu_ticks"])

    out: list[dict[str, Any]] = []
    for item in after:
        key = (int(item["pid"]), int(item["tid"]))
        curr = item.get("cpu_ticks")
        delta: int | None = None
        if isinstance(curr, int) and key in prev_map:
            delta = max(0, curr - prev_map[key])
        out.append(
            {
                "pid": key[0],
                "tid": key[1],
                "name": item.get("name") or f"tid-{key[1]}",
                "state": item.get("state"),
                "cpu_ticks": curr if isinstance(curr, int) else None,
                "cpu_delta_ticks": delta,
            }
        )

    out.sort(
        key=lambda r: (
            r["cpu_delta_ticks"] if isinstance(r.get("cpu_delta_ticks"), int) else -1,
            r["cpu_ticks"] if isinstance(r.get("cpu_ticks"), int) else -1,
            r["tid"],
        ),
        reverse=True,
    )
    return out


def _annotate_thread_roles(
    threads: Sequence[dict[str, Any]],
    *,
    wrapper_pids: Sequence[int] | None,
    processes: Sequence[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Attach `process_role` (`wrapper`|`child`) and `process_name` to each thread entry."""
    wrapper_set = {int(p) for p in (wrapper_pids or ())}
    proc_name_by_pid = {
        int(p["pid"]): str(p["name"])
        for p in (processes or ())
        if isinstance(p, dict) and p.get("pid") is not None and p.get("name")
    }
    annotated: list[dict[str, Any]] = []
    for item in threads:
        entry = dict(item)
        pid = int(entry["pid"])
        entry["process_role"] = "wrapper" if pid in wrapper_set else "child"
        if pid in proc_name_by_pid:
            entry["process_name"] = proc_name_by_pid[pid]
        annotated.append(entry)
    return annotated


def _summarize_thread_groups(
    threads: Sequence[dict[str, Any]],
    *,
    window_s: float,
) -> dict[str, dict[str, Any]]:
    """Summarize wrapper vs child/guest thread counts, CPU deltas, and hot threads."""
    eff_win = max(0.1, float(window_s or 1.0))
    groups: dict[str, dict[str, Any]] = {}
    for role in ("wrapper", "child"):
        role_threads = [t for t in threads if t.get("process_role") == role]
        deltas = [t["cpu_delta_ticks"] for t in role_threads if isinstance(t.get("cpu_delta_ticks"), int)]
        hot = [
            t for t in role_threads
            if isinstance(t.get("cpu_delta_ticks"), int) and (t["cpu_delta_ticks"] / eff_win) >= 25.0
        ]
        groups[role] = {
            "thread_count": len(role_threads),
            "total_delta_ticks": sum(deltas) if deltas else None,
            "max_delta_ticks": max(deltas) if deltas else None,
            "hot_threads": hot[:8],
            "threads": role_threads,
        }
    return groups


def extract_driver_log_lines(logcat_text: str, *, max_lines: int = 50) -> list[str]:
    """Filter recent GPU/graphics driver-related lines from logcat text."""
    if not logcat_text:
        return []
    matched = [ln.strip() for ln in logcat_text.splitlines() if ln.strip() and _DRIVER_LOG_RE.search(ln)]
    return matched[-max_lines:]


def classify_heuristic_hint(
    *,
    process_memory: dict[str, Any],
    thread_cpu_delta: dict[str, Any],
) -> tuple[str, list[str]]:
    """Return a neutral heuristic hint and supporting observations (never a definitive verdict)."""
    basis: list[str] = []

    if process_memory.get("status") == "available":
        pids = process_memory.get("pids")
        if isinstance(pids, list) and len(pids) == 0:
            basis.append("target package has no visible process in ps snapshot")
            return "process_not_visible", basis

        mem_avail = process_memory.get("mem_available_kb")
        mem_total = process_memory.get("mem_total_kb")
        if isinstance(mem_avail, int):
            low_abs = mem_avail <= 256 * 1024
            low_ratio = isinstance(mem_total, int) and mem_total > 0 and (mem_avail / mem_total) <= 0.08
            if low_abs or low_ratio:
                basis.append(f"MemAvailable is low ({mem_avail} kB)")
                return "memory_pressure", basis

    if thread_cpu_delta.get("status") == "available":
        threads = thread_cpu_delta.get("threads") or []
        window_s = max(0.1, float(thread_cpu_delta.get("window_s") or 1.0))
        deltas = [
            int(t["cpu_delta_ticks"])
            for t in threads
            if isinstance(t, dict) and isinstance(t.get("cpu_delta_ticks"), int)
        ]
        if deltas:
            max_rate = max(deltas) / window_s
            total_rate = sum(deltas) / window_s
            if max_rate >= 25.0:
                hottest = max(
                    (t for t in threads if isinstance(t, dict) and isinstance(t.get("cpu_delta_ticks"), int)),
                    key=lambda t: int(t["cpu_delta_ticks"]),
                )
                role = hottest.get("process_role")
                proc_name = hottest.get("process_name")
                if role in ("wrapper", "child"):
                    label = f"{role} thread"
                    if proc_name:
                        label = f"{label} in {proc_name}"
                    basis.append(
                        f"at least one {label} ({hottest.get('name') or 'unknown'}) consumed "
                        f"{max(deltas)} ticks over {window_s:.2f}s"
                    )
                else:
                    basis.append(f"at least one thread consumed {max(deltas)} ticks over {window_s:.2f}s")
                return "hot_threads", basis
            if total_rate <= 2.0:
                wrapper_n = sum(
                    1
                    for t in threads
                    if isinstance(t, dict)
                    and isinstance(t.get("cpu_delta_ticks"), int)
                    and t.get("process_role") == "wrapper"
                )
                child_n = sum(
                    1
                    for t in threads
                    if isinstance(t, dict)
                    and isinstance(t.get("cpu_delta_ticks"), int)
                    and t.get("process_role") == "child"
                )
                if wrapper_n or child_n:
                    basis.append(
                        f"all {len(deltas)} observed threads (wrapper={wrapper_n}, child={child_n}) "
                        f"had near-zero CPU delta ({sum(deltas)} ticks)"
                    )
                else:
                    basis.append(f"all {len(deltas)} observed threads had near-zero CPU delta ({sum(deltas)} ticks)")
                return "all_threads_idle", basis
            basis.append(
                f"moderate thread CPU activity observed (max={max(deltas)} ticks, total={sum(deltas)} ticks)"
            )
            return "indeterminate", basis

    basis.append("insufficient process or per-thread delta evidence for a stronger hint")
    return "indeterminate", basis


# ---------------------------------------------------------------------------
# Stateful trackers: Present ring deduplication, Layer discovery,
# Stall watchdog
# ---------------------------------------------------------------------------


class PresentRingTracker:
    """Deduplicates 127-frame SurfaceFlinger latency rings and detects truncation across polls."""

    def __init__(self) -> None:
        self.last_present_ns: int | None = None
        self.last_refresh_period_ns: int | None = None
        self.last_refresh_hz: float | None = None
        self.total_valid_presents: int = 0
        self._has_baseline: bool = False

    def reset(self) -> None:
        """Clear ring state when the measurement epoch changes."""
        self.last_present_ns = None
        self.total_valid_presents = 0
        self._has_baseline = False

    def ingest(self, raw_text: str) -> dict[str, Any]:
        """Parse one `dumpsys SurfaceFlinger --latency` snapshot and extract new presents/deltas."""
        parsed = parse_surfaceflinger_frames(raw_text)
        if not parsed["readable"]:
            return {
                "readable": False,
                "refresh_period_ns": None,
                "refresh_hz": None,
                "new_presents": None,
                "new_timestamps_ns": [],
                "deltas_ms": [],
                "ring_truncated": None,
                "last_present_ns": None,
                "is_initial_fill": False,
                "rejected_frames": parsed["rejected_frames"],
            }

        self.last_refresh_period_ns = parsed["refresh_period_ns"]
        self.last_refresh_hz = parsed["refresh_hz"]
        timestamps: list[int] = parsed["timestamps_ns"]

        if not timestamps:
            return {
                "readable": True,
                "refresh_period_ns": self.last_refresh_period_ns,
                "refresh_hz": self.last_refresh_hz,
                "new_presents": 0,
                "new_timestamps_ns": [],
                "deltas_ms": [],
                "ring_truncated": False,
                "last_present_ns": self.last_present_ns,
                "is_initial_fill": False,
                "rejected_frames": parsed["rejected_frames"],
            }

        if self.last_present_ns is None:
            deltas_ms = [
                (timestamps[i] - timestamps[i - 1]) / 1e6
                for i in range(1, len(timestamps))
                if timestamps[i] > timestamps[i - 1]
            ]
            self.last_present_ns = timestamps[-1]
            self.total_valid_presents += len(timestamps)
            self._has_baseline = True
            return {
                "readable": True,
                "refresh_period_ns": self.last_refresh_period_ns,
                "refresh_hz": self.last_refresh_hz,
                "new_presents": len(timestamps),
                "new_timestamps_ns": list(timestamps),
                "deltas_ms": deltas_ms,
                "ring_truncated": False,
                "last_present_ns": self.last_present_ns,
                "is_initial_fill": True,
                "rejected_frames": parsed["rejected_frames"],
            }

        oldest = timestamps[0]
        truncated = oldest > self.last_present_ns
        if truncated:
            new_ts = list(timestamps)
            deltas_ms = [
                (new_ts[i] - new_ts[i - 1]) / 1e6
                for i in range(1, len(new_ts))
                if new_ts[i] > new_ts[i - 1]
            ]
        else:
            new_ts = [t for t in timestamps if t > self.last_present_ns]
            deltas_ms = []
            prev = self.last_present_ns
            for ts in new_ts:
                if ts > prev:
                    deltas_ms.append((ts - prev) / 1e6)
                    prev = ts

        if new_ts:
            self.last_present_ns = max(self.last_present_ns, new_ts[-1])
            self.total_valid_presents += len(new_ts)

        return {
            "readable": True,
            "refresh_period_ns": self.last_refresh_period_ns,
            "refresh_hz": self.last_refresh_hz,
            "new_presents": len(new_ts),
            "new_timestamps_ns": new_ts,
            "deltas_ms": deltas_ms,
            "ring_truncated": truncated,
            "last_present_ns": self.last_present_ns,
            "is_initial_fill": False,
            "rejected_frames": parsed["rejected_frames"],
        }


class SurfaceLayerDiscoverer:
    """Auto-discovers active `SurfaceView`/BLAST layers and tracks `measurement_epoch`."""

    def __init__(self, *, manual_layer: str | None = None) -> None:
        self.manual_layer: str | None = manual_layer.strip() if manual_layer and manual_layer.strip() else None
        self.current_layer: str | None = self.manual_layer
        self.measurement_epoch: int = 1 if self.manual_layer else 0
        self.candidate_last_ts: dict[str, int] = {}
        self.last_candidates: list[str] = []
        self._epoch_bumped_on_loss: bool = False

    def _bind_layer(self, layer: str) -> bool:
        """Bind `layer`, incrementing `measurement_epoch` when a new or replacement layer binds."""
        epoch_changed = False
        if self.current_layer is None:
            if self._epoch_bumped_on_loss:
                self._epoch_bumped_on_loss = False
            else:
                self.measurement_epoch += 1
                epoch_changed = True
            self.current_layer = layer
        elif self.current_layer != layer:
            self.current_layer = layer
            self.measurement_epoch += 1
            self._epoch_bumped_on_loss = False
            epoch_changed = True
        return epoch_changed

    def _mark_layer_lost(self) -> bool:
        if self.current_layer is None:
            return False
        self.current_layer = None
        self.measurement_epoch += 1
        self._epoch_bumped_on_loss = True
        return True

    def _probe_latency(self, adb: Any, layer: str, timeout_s: float) -> tuple[bool, str]:
        ok, out, _ = _run_shell(adb, "dumpsys", "SurfaceFlinger", "--latency", shlex.quote(layer), timeout=timeout_s)
        return ok, out

    def resolve(
        self,
        adb: Any,
        *,
        package: str | None,
        timeout_s: float = DEFAULT_CMD_TIMEOUT_S,
        allow_switch_probe: bool = False,
    ) -> dict[str, Any]:
        """Resolve the active layer for this poll.

        Returns a dict containing `layer`, `layer_status`, `candidates`, `measurement_epoch`,
        `epoch_changed`, `manual_override`, `raw_latency` (if already fetched), and `adb_ok`.
        """
        if self.manual_layer is not None:
            ok, raw = self._probe_latency(adb, self.manual_layer, timeout_s)
            parsed = parse_surfaceflinger_frames(raw) if ok else {"readable": False}
            if ok and parsed["readable"]:
                return {
                    "layer": self.manual_layer,
                    "layer_status": "manual",
                    "candidates": [self.manual_layer],
                    "measurement_epoch": self.measurement_epoch,
                    "epoch_changed": False,
                    "manual_override": True,
                    "raw_latency": raw,
                    "adb_ok": True,
                }
            return {
                "layer": self.manual_layer,
                "layer_status": "unavailable",
                "candidates": [self.manual_layer],
                "measurement_epoch": self.measurement_epoch,
                "epoch_changed": False,
                "manual_override": True,
                "raw_latency": None,
                "adb_ok": ok,
            }

        if not package:
            return {
                "layer": self.current_layer,
                "layer_status": "unavailable",
                "candidates": [],
                "measurement_epoch": self.measurement_epoch,
                "epoch_changed": False,
                "manual_override": False,
                "raw_latency": None,
                "adb_ok": True,
            }

        list_ok, list_raw, _ = _run_shell(adb, "dumpsys", "SurfaceFlinger", "--list", timeout=timeout_s)
        if not list_ok:
            return {
                "layer": self.current_layer,
                "layer_status": "unavailable",
                "candidates": list(self.last_candidates),
                "measurement_epoch": self.measurement_epoch,
                "epoch_changed": False,
                "manual_override": False,
                "raw_latency": None,
                "adb_ok": False,
            }

        layers = parse_surfaceflinger_list(list_raw)
        candidates = filter_surface_candidates(layers, package)
        self.last_candidates = list(candidates)

        # Prune stale candidate baselines that are no longer in the layer list.
        cand_set = set(candidates)
        for stale in list(self.candidate_last_ts):
            if stale not in cand_set:
                self.candidate_last_ts.pop(stale, None)

        epoch_changed = False
        if self.current_layer is not None and self.current_layer not in cand_set:
            epoch_changed = self._mark_layer_lost()

        if self.current_layer is not None:
            ok, raw = self._probe_latency(adb, self.current_layer, timeout_s)
            if not ok:
                return {
                    "layer": self.current_layer,
                    "layer_status": "unavailable",
                    "candidates": candidates,
                    "measurement_epoch": self.measurement_epoch,
                    "epoch_changed": epoch_changed,
                    "manual_override": False,
                    "raw_latency": None,
                    "adb_ok": False,
                }
            parsed = parse_surfaceflinger_frames(raw)
            cur_ts = parsed["timestamps_ns"][-1] if parsed["timestamps_ns"] else None
            prev_ts = self.candidate_last_ts.get(self.current_layer)
            cur_advancing = cur_ts is not None and (prev_ts is None or cur_ts > prev_ts)
            if cur_ts is not None:
                self.candidate_last_ts[self.current_layer] = cur_ts

            # If current layer stopped advancing and other candidates exist, probe them for replacement.
            if allow_switch_probe and not cur_advancing and len(candidates) > 1:
                advancing_others: list[tuple[str, str]] = []
                for cand in candidates[:_MAX_DISCOVERY_CANDIDATES]:
                    if cand == self.current_layer:
                        continue
                    c_ok, c_raw = self._probe_latency(adb, cand, timeout_s)
                    if not c_ok:
                        continue
                    c_parsed = parse_surfaceflinger_frames(c_raw)
                    if not c_parsed["readable"] or not c_parsed["timestamps_ns"]:
                        continue
                    c_max = c_parsed["timestamps_ns"][-1]
                    c_prev = self.candidate_last_ts.get(cand)
                    self.candidate_last_ts[cand] = c_max
                    if c_prev is not None and c_max > c_prev:
                        advancing_others.append((cand, c_raw))
                selected_other = _select_advancing_candidate(advancing_others)
                if selected_other is not None:
                    new_layer, new_raw = selected_other
                    epoch_changed = self._bind_layer(new_layer) or epoch_changed
                    return {
                        "layer": new_layer,
                        "layer_status": "active",
                        "candidates": candidates,
                        "measurement_epoch": self.measurement_epoch,
                        "epoch_changed": epoch_changed,
                        "manual_override": False,
                        "raw_latency": new_raw,
                        "adb_ok": True,
                    }

            return {
                "layer": self.current_layer,
                "layer_status": "active" if parsed["readable"] else "unavailable",
                "candidates": candidates,
                "measurement_epoch": self.measurement_epoch,
                "epoch_changed": epoch_changed,
                "manual_override": False,
                "raw_latency": raw if parsed["readable"] else None,
                "adb_ok": True,
            }

        # No current layer bound: discover from candidates.
        if not candidates:
            return {
                "layer": None,
                "layer_status": "unavailable",
                "candidates": [],
                "measurement_epoch": self.measurement_epoch,
                "epoch_changed": epoch_changed,
                "manual_override": False,
                "raw_latency": None,
                "adb_ok": True,
            }

        if len(candidates) == 1:
            cand = candidates[0]
            ok, raw = self._probe_latency(adb, cand, timeout_s)
            if not ok:
                return {
                    "layer": None,
                    "layer_status": "unavailable",
                    "candidates": candidates,
                    "measurement_epoch": self.measurement_epoch,
                    "epoch_changed": epoch_changed,
                    "manual_override": False,
                    "raw_latency": None,
                    "adb_ok": False,
                }
            parsed = parse_surfaceflinger_frames(raw)
            if not parsed["readable"]:
                return {
                    "layer": None,
                    "layer_status": "unavailable",
                    "candidates": candidates,
                    "measurement_epoch": self.measurement_epoch,
                    "epoch_changed": epoch_changed,
                    "manual_override": False,
                    "raw_latency": None,
                    "adb_ok": True,
                }
            if parsed["timestamps_ns"]:
                self.candidate_last_ts[cand] = parsed["timestamps_ns"][-1]
            epoch_changed = self._bind_layer(cand) or epoch_changed
            return {
                "layer": cand,
                "layer_status": "active",
                "candidates": candidates,
                "measurement_epoch": self.measurement_epoch,
                "epoch_changed": epoch_changed,
                "manual_override": False,
                "raw_latency": raw,
                "adb_ok": True,
            }

        # Multiple candidates: pick the unique candidate whose valid timestamps advance across polls.
        advancing: list[tuple[str, str]] = []
        any_probe_ok = False
        for cand in candidates[:_MAX_DISCOVERY_CANDIDATES]:
            ok, raw = self._probe_latency(adb, cand, timeout_s)
            if not ok:
                continue
            any_probe_ok = True
            parsed = parse_surfaceflinger_frames(raw)
            if not parsed["readable"] or not parsed["timestamps_ns"]:
                continue
            max_ts = parsed["timestamps_ns"][-1]
            prev_ts = self.candidate_last_ts.get(cand)
            self.candidate_last_ts[cand] = max_ts
            if prev_ts is not None and max_ts > prev_ts:
                advancing.append((cand, raw))

        if not any_probe_ok:
            return {
                "layer": None,
                "layer_status": "unavailable",
                "candidates": candidates,
                "measurement_epoch": self.measurement_epoch,
                "epoch_changed": epoch_changed,
                "manual_override": False,
                "raw_latency": None,
                "adb_ok": False,
            }

        selected = _select_advancing_candidate(advancing)
        if selected is not None:
            chosen, chosen_raw = selected
            epoch_changed = self._bind_layer(chosen) or epoch_changed
            return {
                "layer": chosen,
                "layer_status": "active",
                "candidates": candidates,
                "measurement_epoch": self.measurement_epoch,
                "epoch_changed": epoch_changed,
                "manual_override": False,
                "raw_latency": chosen_raw,
                "adb_ok": True,
            }

        return {
            "layer": None,
            "layer_status": "ambiguous",
            "candidates": candidates,
            "measurement_epoch": self.measurement_epoch,
            "epoch_changed": epoch_changed,
            "manual_override": False,
            "raw_latency": None,
            "adb_ok": True,
        }


class StallWatchdog:
    """Presentation stall watchdog. Never kills or force-stops the app."""

    def __init__(
        self,
        *,
        stall_sec: float = DEFAULT_STALL_SEC,
        stall_followup_sec: float | None = DEFAULT_STALL_FOLLOWUP_SEC,
    ) -> None:
        if stall_sec <= 0:
            raise ValueError("stall_sec must be > 0")
        if stall_followup_sec is not None and stall_followup_sec <= 0:
            raise ValueError("stall_followup_sec must be > 0")
        self.stall_sec = float(stall_sec)
        self.stall_followup_sec = float(stall_followup_sec) if stall_followup_sec is not None else None
        self.armed: bool = False
        self.never_presented_s: float = 0.0
        self.no_present_s: float | None = None
        self.episode_counter: int = 0
        self.episode_id: str | None = None
        self.incident_emitted: bool = False
        self.followup_emitted: bool = False

    def snapshot(self, *, paused: bool = False, pause_reason: str | None = None) -> dict[str, Any]:
        return {
            "armed": self.armed,
            "paused": paused,
            "pause_reason": pause_reason,
            "never_presented_s": round(self.never_presented_s, 3),
            "no_present_s": round(self.no_present_s, 3) if self.no_present_s is not None else None,
            "stall_sec": self.stall_sec,
            "stall_followup_sec": self.stall_followup_sec,
            "episode_id": self.episode_id,
            "incident_emitted": self.incident_emitted,
            "followup_emitted": self.followup_emitted,
        }

    def update(
        self,
        *,
        dt_s: float,
        new_presents: int | None,
        presentation_available: bool,
        foreground_status: str,
        screen_state: str,
        adb_ok: bool,
        wall_time_s: float | None = None,
    ) -> dict[str, Any]:
        """Advance watchdog timers and return `{"state": ..., "triggers": [...]}`."""
        pause_reason: str | None = None
        if not adb_ok:
            pause_reason = "adb_unavailable"
        elif screen_state == "off":
            pause_reason = "screen_off"
        elif screen_state == "unknown":
            pause_reason = "screen_unknown"
        elif foreground_status == "background":
            pause_reason = "background"
        elif foreground_status == "unknown":
            pause_reason = "foreground_unknown"
        elif not presentation_available or new_presents is None:
            pause_reason = "presentation_unavailable"

        paused = pause_reason is not None
        triggers: list[dict[str, Any]] = []
        elapsed = max(0.0, float(dt_s))
        now_wall = wall_time_s if wall_time_s is not None else time.time()

        if not paused:
            if new_presents is not None and new_presents > 0:
                self.armed = True
                self.no_present_s = 0.0
                self.episode_id = None
                self.incident_emitted = False
                self.followup_emitted = False
            else:
                if not self.armed:
                    self.never_presented_s = round(self.never_presented_s + elapsed, 3)
                    self.no_present_s = None
                else:
                    self.no_present_s = round((self.no_present_s or 0.0) + elapsed, 3)
                    if not self.incident_emitted and self.no_present_s >= self.stall_sec:
                        self.episode_counter += 1
                        self.episode_id = _make_episode_id(self.episode_counter, now_wall)
                        self.incident_emitted = True
                        triggers.append(
                            {
                                "stage": "initial",
                                "threshold_s": self.stall_sec,
                                "episode_id": self.episode_id,
                                "no_present_s": self.no_present_s,
                            }
                        )
                    if (
                        self.incident_emitted
                        and not self.followup_emitted
                        and self.stall_followup_sec is not None
                        and self.stall_followup_sec > self.stall_sec
                        and self.no_present_s >= self.stall_followup_sec
                    ):
                        self.followup_emitted = True
                        triggers.append(
                            {
                                "stage": "followup",
                                "threshold_s": self.stall_followup_sec,
                                "episode_id": self.episode_id,
                                "no_present_s": self.no_present_s,
                            }
                        )

        return {
            "state": self.snapshot(paused=paused, pause_reason=pause_reason),
            "triggers": triggers,
        }


# ---------------------------------------------------------------------------
# Device probing helpers
# ---------------------------------------------------------------------------


def _collect_process_and_threads(
    adb: Any,
    package: str | None,
    *,
    prev_threads: Sequence[dict[str, Any]] | None = None,
    timeout_s: float = DEFAULT_CMD_TIMEOUT_S,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Collect target package + same-UID/child process RSS and optional `ps -T` per-thread CPU ticks."""
    unavailable = {
        "status": "unavailable",
        "pids": None,
        "wrapper_pids": None,
        "child_pids": None,
        "app_uid": None,
        "process_count": None,
        "rss_kb": None,
        "threads_status": "unavailable",
        "thread_count": None,
        "wrapper_thread_count": None,
        "child_thread_count": None,
        "threads": None,
        "_processes": None,
    }
    if not package:
        return dict(unavailable), []

    proc_info: dict[str, Any] | None = None
    ps_out = ""
    for cols in (
        "PID,PPID,UID,USER,RSS,NAME,ARGS",
        "PID,UID,USER,NAME",
        "PID,PPID,RSS,NAME,ARGS",
        "PID,PPID,RSS,NAME",
    ):
        ps_ok, cand_out, _ = _run_shell(adb, "ps", "-A", "-o", cols, timeout=timeout_s)
        if ps_ok and cand_out.strip():
            cand_info = parse_ps_processes(cand_out, package)
            if cand_info["status"] == "available":
                ps_out = cand_out
                proc_info = cand_info
                break
    if proc_info is None:
        return dict(unavailable), []

    if proc_info.get("app_uid") is None and _ps_has_uid_columns(ps_out):
        pkg_ok, pkg_out, _ = _run_shell(adb, "dumpsys", "package", package, timeout=timeout_s)
        if pkg_ok and pkg_out.strip():
            pkg_uid = parse_package_uid(pkg_out)
            if pkg_uid is not None:
                proc_info = parse_ps_processes(ps_out, package, target_uid=pkg_uid)

    pids: list[int] = proc_info["pids"] or []
    wrapper_pids: list[int] = proc_info["wrapper_pids"] or []
    child_pids: list[int] = proc_info["child_pids"] or []
    processes: list[dict[str, Any]] = proc_info["processes"] or []
    threads_raw: list[dict[str, Any]] = []
    threads_status = "unavailable"
    thread_count: int | None = None
    wrapper_thread_count: int | None = None
    child_thread_count: int | None = None
    threads_out: list[dict[str, Any]] | None = None

    if pids:
        pid_csv = ",".join(str(p) for p in pids)
        t_ok, t_out, _ = _run_shell(adb, "ps", "-T", "-p", pid_csv, "-o", "PID,TID,S,TIME,NAME", timeout=timeout_s)
        if not t_ok or not t_out.strip():
            t_ok, t_out, _ = _run_shell(adb, "ps", "-T", "-p", pid_csv, timeout=timeout_s)
        if t_ok and t_out.strip():
            threads_raw = parse_ps_threads(t_out, target_pids=set(pids))
            if threads_raw:
                threads_status = "available"
                thread_count = len(threads_raw)
                with_deltas = _annotate_thread_roles(
                    compute_thread_deltas(prev_threads or (), threads_raw),
                    wrapper_pids=wrapper_pids,
                    processes=processes,
                )
                wrapper_thread_count = sum(1 for t in with_deltas if t.get("process_role") == "wrapper")
                child_thread_count = sum(1 for t in with_deltas if t.get("process_role") == "child")
                threads_out = with_deltas[:_MAX_TIMELINE_THREADS]

    return (
        {
            "status": "available",
            "pids": pids,
            "wrapper_pids": wrapper_pids,
            "child_pids": child_pids,
            "app_uid": proc_info["app_uid"],
            "process_count": proc_info["process_count"],
            "rss_kb": proc_info["rss_kb"],
            "threads_status": threads_status,
            "thread_count": thread_count,
            "wrapper_thread_count": wrapper_thread_count,
            "child_thread_count": child_thread_count,
            "threads": threads_out,
            "_processes": processes,
        },
        threads_raw,
    )


def _collect_memory(adb: Any, *, timeout_s: float = DEFAULT_CMD_TIMEOUT_S) -> dict[str, Any]:
    ok, raw, _ = _run_shell(adb, "cat", "/proc/meminfo", timeout=timeout_s)
    if not ok or not raw.strip():
        return {
            "status": "unavailable",
            "mem_total_kb": None,
            "mem_available_kb": None,
            "swap_total_kb": None,
            "swap_free_kb": None,
        }
    parsed = parse_meminfo(raw)
    if parsed.get("mem_total_kb") is None and parsed.get("mem_available_kb") is None:
        return {
            "status": "unavailable",
            "mem_total_kb": None,
            "mem_available_kb": None,
            "swap_total_kb": None,
            "swap_free_kb": None,
        }
    return {
        "status": "available",
        "mem_total_kb": parsed.get("mem_total_kb"),
        "mem_available_kb": parsed.get("mem_available_kb"),
        "swap_total_kb": parsed.get("swap_total_kb"),
        "swap_free_kb": parsed.get("swap_free_kb"),
    }


def _collect_thermals(adb: Any, *, timeout_s: float = DEFAULT_CMD_TIMEOUT_S) -> dict[str, Any]:
    ok, raw, _ = _run_shell(adb, "dumpsys", "thermalservice", timeout=timeout_s)
    if not ok or not raw.strip():
        return {
            "status": "unavailable",
            "thermal_status": None,
            "max_soc_c": None,
            "battery_c": None,
            "skin_c": None,
        }
    th = _combine_thermals(raw, {})
    if th.get("status") is None and th.get("max_soc_c") is None and th.get("battery_c") is None and th.get("skin_c") is None:
        return {
            "status": "unavailable",
            "thermal_status": None,
            "max_soc_c": None,
            "battery_c": None,
            "skin_c": None,
        }
    return {
        "status": "available",
        "thermal_status": th.get("status"),
        "max_soc_c": th.get("max_soc_c"),
        "battery_c": th.get("battery_c"),
        "skin_c": th.get("skin_c"),
    }


def _collect_app_and_screen(adb: Any, *, timeout_s: float = DEFAULT_CMD_TIMEOUT_S) -> tuple[bool, str | None, str]:
    """Query foreground package and screen state; returns `(adb_ok, foreground_pkg, screen_state)`."""
    act_ok, act_raw, _ = _run_shell(adb, "dumpsys", "activity", "activities", timeout=timeout_s)
    fg_pkg = parse_foreground_package(act_raw) if act_ok else None

    win_ok = False
    win_raw = ""
    if fg_pkg is None:
        win_ok, win_raw, _ = _run_shell(adb, "dumpsys", "window", timeout=timeout_s)
        if win_ok:
            fg_pkg = parse_foreground_package("", win_raw)

    pwr_ok, pwr_raw, _ = _run_shell(adb, "dumpsys", "power", timeout=timeout_s)
    screen_state = parse_screen_state(pwr_raw) if pwr_ok else "unknown"
    if screen_state == "unknown" and win_raw:
        screen_state = parse_screen_state(win_raw)
    if screen_state == "unknown":
        disp_ok, disp_raw, _ = _run_shell(adb, "dumpsys", "display", timeout=timeout_s)
        if disp_ok:
            screen_state = parse_screen_state(disp_raw)

    adb_ok = act_ok or win_ok or pwr_ok
    return adb_ok, fg_pkg, screen_state


# ---------------------------------------------------------------------------
# Incident bundle capture (async worker with bounded timeouts)
# ---------------------------------------------------------------------------


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def capture_incident_bundle(
    adb: Any,
    *,
    out_dir: Path,
    episode_id: str,
    stage: str,
    threshold_s: float,
    no_present_s: float,
    measurement_epoch: int,
    package: str | None,
    surface_layer: str | None,
    layer_status: str,
    layer_candidates: Sequence[str],
    manual_override: bool,
    preceding_timeline: Sequence[dict[str, Any]],
    no_screenshot: bool = False,
    cmd_timeout_s: float = DEFAULT_CMD_TIMEOUT_S,
    screenshot_timeout_s: float = DEFAULT_SCREENSHOT_TIMEOUT_S,
    thread_delta_window_s: float = DEFAULT_THREAD_DELTA_WINDOW_S,
    sleep_fn: Callable[[float], None] = time.sleep,
    wall_time_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Capture one bounded no-present incident bundle and write it atomically to disk."""
    ep_dir = Path(out_dir) / "incidents" / episode_id
    ep_dir.mkdir(parents=True, exist_ok=True)
    bundle_path = ep_dir / _bundle_filename(threshold_s)

    # 1. Raw latency text
    if surface_layer:
        lat_ok, lat_raw, lat_err = _run_shell(
            adb, "dumpsys", "SurfaceFlinger", "--latency", shlex.quote(surface_layer), timeout=cmd_timeout_s
        )
        raw_latency: dict[str, Any] = {
            "status": "available" if (lat_ok and lat_raw.strip()) else "unavailable",
            "text": lat_raw[:_MAX_RAW_LATENCY_CHARS] if (lat_ok and lat_raw.strip()) else None,
            "error": lat_err if not lat_ok else None,
        }
    else:
        raw_latency = {"status": "unavailable", "text": None, "error": "no surface layer bound"}

    # 2. Process + RSS + MemAvailable + 1s two-sample ps -T thread CPU deltas
    proc1, threads1 = _collect_process_and_threads(adb, package, timeout_s=cmd_timeout_s)
    proc1_processes = proc1.pop("_processes", None)
    mem_info = _collect_memory(adb, timeout_s=cmd_timeout_s)

    pids = proc1.get("pids") if proc1.get("status") == "available" else None
    thread_cpu_delta: dict[str, Any]
    if pids and threads1:
        window_s = max(0.0, float(thread_delta_window_s))
        if window_s > 0:
            sleep_fn(window_s)
        pid_csv = ",".join(str(p) for p in pids)
        t2_ok, t2_out, t2_err = _run_shell(adb, "ps", "-T", "-p", pid_csv, "-o", "PID,TID,S,TIME,NAME", timeout=cmd_timeout_s)
        if not t2_ok or not t2_out.strip():
            t2_ok, t2_out, t2_err = _run_shell(adb, "ps", "-T", "-p", pid_csv, timeout=cmd_timeout_s)
        threads2 = parse_ps_threads(t2_out, target_pids=set(pids)) if (t2_ok and t2_out.strip()) else []
        if threads2:
            deltas = _annotate_thread_roles(
                compute_thread_deltas(threads1, threads2),
                wrapper_pids=proc1.get("wrapper_pids"),
                processes=proc1_processes,
            )
            numeric_deltas = [d["cpu_delta_ticks"] for d in deltas if isinstance(d.get("cpu_delta_ticks"), int)]
            total_delta = sum(numeric_deltas) if numeric_deltas else None
            eff_win = max(0.1, window_s)
            hot = [
                d for d in deltas
                if isinstance(d.get("cpu_delta_ticks"), int) and (d["cpu_delta_ticks"] / eff_win) >= 25.0
            ]
            grouped = _summarize_thread_groups(deltas, window_s=window_s)
            thread_cpu_delta = {
                "status": "available",
                "window_s": round(window_s, 3),
                "thread_count": len(deltas),
                "total_delta_ticks": total_delta,
                "hot_threads": hot[:8],
                "wrapper_threads": grouped["wrapper"],
                "child_threads": grouped["child"],
                "threads": deltas,
                "error": None,
            }
        else:
            thread_cpu_delta = {
                "status": "unavailable",
                "window_s": round(window_s, 3),
                "thread_count": None,
                "total_delta_ticks": None,
                "hot_threads": None,
                "wrapper_threads": None,
                "child_threads": None,
                "threads": None,
                "error": t2_err or "second ps -T sample returned no thread rows",
            }
    else:
        thread_cpu_delta = {
            "status": "unavailable",
            "window_s": round(max(0.0, float(thread_delta_window_s)), 3),
            "thread_count": None,
            "total_delta_ticks": None,
            "hot_threads": None,
            "wrapper_threads": None,
            "child_threads": None,
            "threads": None,
            "error": "per-thread ps -T data unavailable",
        }

    process_memory = {
        "status": proc1["status"],
        "pids": proc1["pids"],
        "wrapper_pids": proc1["wrapper_pids"],
        "child_pids": proc1["child_pids"],
        "app_uid": proc1["app_uid"],
        "process_count": proc1["process_count"],
        "rss_kb": proc1["rss_kb"],
        "memory_status": mem_info["status"],
        "mem_total_kb": mem_info["mem_total_kb"],
        "mem_available_kb": mem_info["mem_available_kb"],
        "swap_total_kb": mem_info["swap_total_kb"],
        "swap_free_kb": mem_info["swap_free_kb"],
    }

    # 3. Thermal state
    thermals = _collect_thermals(adb, timeout_s=cmd_timeout_s)

    # 4. Logcat tail + crash buffer + tagged driver lines
    lc_ok, lc_raw, lc_err = _run_shell(adb, "logcat", "-d", "-t", "100", timeout=cmd_timeout_s)
    lc_lines = [ln for ln in lc_raw.splitlines() if ln.strip()][-100:] if (lc_ok and lc_raw.strip()) else None
    driver_lines = extract_driver_log_lines(lc_raw) if (lc_ok and lc_raw.strip()) else None

    cr_ok, cr_raw, cr_err = _run_shell(adb, "logcat", "-b", "crash", "-d", "-t", "50", timeout=cmd_timeout_s)
    cr_lines = [ln for ln in cr_raw.splitlines() if ln.strip()][-50:] if (cr_ok and cr_raw.strip()) else None

    logcat_section = {
        "tail": {
            "status": "available" if lc_ok else "unavailable",
            "lines": lc_lines if lc_ok else None,
            "error": lc_err if not lc_ok else None,
        },
        "crash": {
            "status": "available" if cr_ok else "unavailable",
            "lines": cr_lines if cr_ok else None,
            "error": cr_err if not cr_ok else None,
        },
        "driver_lines": {
            "status": "available" if (lc_ok and driver_lines is not None) else "unavailable",
            "lines": driver_lines if lc_ok else None,
        },
    }

    # 5. Optional screenshot
    screenshot_section: dict[str, Any]
    if no_screenshot:
        screenshot_section = {"status": "disabled", "path": None, "bytes": None}
    else:
        png_bytes: bytes | None = None
        shot_err: str | None = None
        try:
            if hasattr(adb, "exec_out"):
                raw_png = adb.exec_out("screencap", "-p", timeout=screenshot_timeout_s)
                if isinstance(raw_png, (bytes, bytearray)) and bytes(raw_png).startswith(PNG_SIGNATURE):
                    png_bytes = bytes(raw_png)
        except Exception as exc:
            shot_err = redact_text(str(exc), adb)

        if png_bytes is not None:
            shot_name = "screen.png" if (stage == "initial" or not (ep_dir / "screen.png").exists()) else "screen-followup.png"
            shot_path = ep_dir / shot_name
            shot_path.write_bytes(png_bytes)
            screenshot_section = {
                "status": "available",
                "path": str(shot_path),
                "bytes": len(png_bytes),
            }
        else:
            screenshot_section = {
                "status": "unavailable",
                "path": None,
                "bytes": None,
                "error": shot_err or "screencap returned no valid PNG",
            }

    # 6. Neutral heuristic hint (never a definitive GPU hang / deadlock verdict)
    hint, basis = classify_heuristic_hint(
        process_memory=process_memory,
        thread_cpu_delta=thread_cpu_delta,
    )

    bundle = redact_obj(
        {
            "schema": INCIDENT_SCHEMA,
            "incident_type": "no_present",
            "heuristic_hint": hint,
            "heuristic_basis": basis,
            "episode_id": episode_id,
            "stage": stage,
            "threshold_s": threshold_s,
            "captured_at": _utc_iso(wall_time_fn()),
            "no_present_s": round(float(no_present_s), 3),
            "measurement_epoch": measurement_epoch,
            "package": package,
            "surface": {
                "layer": surface_layer,
                "layer_status": layer_status,
                "candidates": list(layer_candidates),
                "manual_override": manual_override,
            },
            "raw_latency": raw_latency,
            "thread_cpu_delta": thread_cpu_delta,
            "process_memory": process_memory,
            "thermals": thermals,
            "logcat": logcat_section,
            "screenshot": screenshot_section,
            "preceding_timeline": list(preceding_timeline),
        },
        adb,
    )

    _atomic_write_json(bundle_path, bundle)
    return {
        "episode_id": episode_id,
        "stage": stage,
        "bundle_path": str(bundle_path),
        "heuristic_hint": bundle["heuristic_hint"],
        "bundle": bundle,
    }


class IncidentCaptureManager:
    """Runs bounded incident bundle captures asynchronously on a dedicated background worker."""

    def __init__(
        self,
        adb: Any,
        *,
        out_dir: Path,
        no_screenshot: bool = False,
        cmd_timeout_s: float = DEFAULT_CMD_TIMEOUT_S,
        screenshot_timeout_s: float = DEFAULT_SCREENSHOT_TIMEOUT_S,
        thread_delta_window_s: float = DEFAULT_THREAD_DELTA_WINDOW_S,
        sleep_fn: Callable[[float], None] = time.sleep,
        wall_time_fn: Callable[[], float] = time.time,
    ) -> None:
        self.adb = adb
        self.out_dir = Path(out_dir)
        self.no_screenshot = no_screenshot
        self.cmd_timeout_s = cmd_timeout_s
        self.screenshot_timeout_s = screenshot_timeout_s
        self.thread_delta_window_s = thread_delta_window_s
        self.sleep_fn = sleep_fn
        self.wall_time_fn = wall_time_fn
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="phonelab-incident",
        )
        self._lock = threading.Lock()
        self._futures: list[concurrent.futures.Future[dict[str, Any]]] = []
        self._completed: list[dict[str, Any]] = []
        self._errors: list[str] = []

    def submit(self, **kwargs: Any) -> Path:
        """Schedule an asynchronous incident capture and return the target bundle path immediately."""
        target = self.out_dir / "incidents" / str(kwargs["episode_id"]) / _bundle_filename(float(kwargs["threshold_s"]))

        def _worker() -> dict[str, Any]:
            return capture_incident_bundle(
                self.adb,
                out_dir=self.out_dir,
                no_screenshot=self.no_screenshot,
                cmd_timeout_s=self.cmd_timeout_s,
                screenshot_timeout_s=self.screenshot_timeout_s,
                thread_delta_window_s=self.thread_delta_window_s,
                sleep_fn=self.sleep_fn,
                wall_time_fn=self.wall_time_fn,
                **kwargs,
            )

        fut = self._executor.submit(_worker)

        def _on_done(f: concurrent.futures.Future[dict[str, Any]]) -> None:
            try:
                res = f.result()
                with self._lock:
                    self._completed.append(res)
            except Exception as exc:
                with self._lock:
                    self._errors.append(redact_text(str(exc), self.adb))

        fut.add_done_callback(_on_done)
        with self._lock:
            self._futures.append(fut)
        return target

    def wait_all(self, timeout: float | None = 30.0) -> list[dict[str, Any]]:
        with self._lock:
            futs = list(self._futures)
        if futs:
            concurrent.futures.wait(futs, timeout=timeout)
        with self._lock:
            return list(self._completed)

    def close(self, *, wait: bool = True, timeout: float | None = 30.0) -> list[dict[str, Any]]:
        if wait:
            self.wait_all(timeout=timeout)
        self._executor.shutdown(wait=wait)
        with self._lock:
            return list(self._completed)

    @property
    def completed(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._completed)

    @property
    def errors(self) -> list[str]:
        with self._lock:
            return list(self._errors)


class FaultMarkerScanner:
    """Turn signature-table hits in `logcat -v monotonic` output into timeline fault markers.

    A marker carries the time the line was logged. Dropbox entries are deliberately not a source:
    they are written long after the fault, which would blame the wrong frame.
    """

    def __init__(self, tables: Sequence[dict[str, Any]], *, session_start_mono_ns: int | None) -> None:
        self.rules = [rule for t in tables for rule in t["rules"] if rule["source"] == "logcat"]
        if not self.rules:
            raise TelemetryError("signature tables contain no 'logcat' rules to place on the timeline")
        self.session_start_mono_ns = session_start_mono_ns
        self.newest_ns = session_start_mono_ns
        self.gaps = 0
        self.total = 0
        self._seen: set[tuple[str, int, str]] = set()

    def scan(self, adb: Any, *, timeout_s: float) -> dict[str, Any]:
        """Poll the log tail once; returns `{"fault_markers": [...], "fault_scan": {...}}`."""
        if self.session_start_mono_ns is None:
            return self._result([], "unavailable", "no_session_clock")
        ok, raw, _ = _run_shell(
            adb, "logcat", "-b", LOGCAT_FAULT_BUFFERS, "-v", "monotonic", "-d", "-t", str(_FAULT_SCAN_TAIL_LINES),
            timeout=timeout_s,
        )
        if not ok:
            return self._result([], "unavailable", "logcat_failed")
        return self._result(self.ingest(raw, adb=adb), "available", None)

    def _result(self, markers: list[dict[str, Any]], status: str, reason: str | None) -> dict[str, Any]:
        return {"fault_markers": markers, "fault_scan": {"status": status, "reason": reason, "gaps": self.gaps}}

    def ingest(self, text: str, *, adb: Any = None) -> list[dict[str, Any]]:
        start_ns = self.session_start_mono_ns or 0
        rows = [(ns, ln.strip()) for ln in text.splitlines() if (ns := logcat_line_mono_ns(ln)) is not None]
        if not rows:
            return []
        oldest_ns = min(ns for ns, _ in rows)
        if self.newest_ns is not None and oldest_ns > self.newest_ns:
            self.gaps += 1  # lines were logged and evicted from the tail between two polls
        self.newest_ns = max(self.newest_ns or 0, max(ns for ns, _ in rows))
        self._seen = {k for k in self._seen if k[1] >= oldest_ns}

        markers: list[dict[str, Any]] = []
        for rule in self.rules:
            current: dict[str, Any] | None = None
            last_ns = 0
            for ns, line in rows:
                key = (rule["id"], ns, line)
                if ns < start_ns or key in self._seen or is_env_dump_line(line) or not rule["compiled"].search(line):
                    continue
                self._seen.add(key)
                if current is not None and ns - last_ns <= _FAULT_BURST_NS:
                    current["count"] += 1  # one fault often dumps many matching lines
                else:
                    current = {
                        "id": rule["id"],
                        "domain": rule["domain"],
                        "severity": rule["severity"],
                        "source": "logcat",
                        "mono_ns": ns,
                        "monotonic_s": round((ns - start_ns) / 1e9, 3),
                        "count": 1,
                        "line": redact_text(line, adb),
                    }
                    markers.append(current)
                last_ns = ns
        self.total += len(markers)
        return sorted(markers, key=lambda m: m["mono_ns"])


# ---------------------------------------------------------------------------
# Opt-in boot milestones
# ---------------------------------------------------------------------------

BOOT_MILESTONES_SCHEMA = "phonelab.boot_milestones.v1"
BOOT_STAGES = ("process_seen", "loader_seen", "icd_seen", "graphics_seen", "first_frame")
BOOT_MILESTONES = BOOT_STAGES + ("exit", "timeout")
BOOT_MILESTONE_SOURCES: dict[str, tuple[str, ...]] = {
    "process_seen": ("ps",),
    "loader_seen": ("proc_maps",),
    "icd_seen": ("proc_maps", "driver_stats"),
    "graphics_seen": ("driver_stats",),
    "first_frame": ("surfaceflinger",),
    "exit": ("ps", "logcat"),
    "timeout": ("host_deadline",),
}
BOOT_SOURCES = tuple(dict.fromkeys(s for srcs in BOOT_MILESTONE_SOURCES.values() for s in srcs))
BOOT_UNAVAILABLE_REASONS = (
    "query_failed",
    "access_denied",
    "not_configured",
    "not_enabled",
    "no_rows_for_process",
    "no_readable_layer",
    "no_session_clock",
)
BOOT_INDETERMINATE_REASONS = (
    "not_polled",
    "source_unavailable",
    "not_observed",
    "no_pattern",
    "fallback_mapped",
    "contradictory_mapping",
    "layer_not_attributable",
)
DEFAULT_BOOT_TIMEOUT_S = 30.0
_MAX_BOOT_MAPS_PIDS = 4
_BOOT_NOTE = "next_unobserved is the first milestone without evidence, not proof of which component hung"


def _require_boot_token(kind: str, value: Any, allowed: Sequence[str]) -> str:
    """Accept only closed-vocabulary tokens, so no device text can reach the summary."""
    if not isinstance(value, str) or value not in allowed:
        raise TelemetryError(f"unsupported boot milestone {kind}; expected one of {tuple(allowed)}")
    return value


class BootMilestoneTracker:
    """Bounded, evidence-only record of how far one app launch was seen to get.

    Pass an instance to `run_telemetry(boot_tracker=...)`, or drive `start` / `confirm` /
    `mark_source` / `check_timeout` directly. One instance covers one launch.

    - `observed_s` is host monotonic time since `start`, when evidence was first read: an upper
      bound on when the milestone happened. `device_mono_ns` is the device's own `CLOCK_MONOTONIC`
      time where the source has one. The two clocks are never compared.
    - Only positive evidence confirms a milestone, and later ones never imply earlier ones.
      Everything else stays `indeterminate`, including a readable map without a match (the
      library may be static, renamed, or in another process).
    - `loader_pattern` / `icd_pattern` are caller-supplied path regexes for `check-maps` evidence.
      Android's zygote preloads some graphics libraries into every app, so a pattern that matches
      those proves only that the library is mapped, not that the app opened it.
    - The summary holds closed-vocabulary tokens and numbers only: no package name, PID, library
      path, or log line.
    """

    def __init__(
        self,
        package: str,
        *,
        timeout_s: float = DEFAULT_BOOT_TIMEOUT_S,
        loader_pattern: str | None = None,
        icd_pattern: str | None = None,
    ) -> None:
        pkg = _validate_package(package)
        if pkg is None:
            raise TelemetryError("boot milestones need a target package")
        if not 0 < timeout_s < float("inf"):
            raise TelemetryError("boot timeout must be finite and > 0")
        self.package = pkg
        self.timeout_s = float(timeout_s)
        self._patterns = {"loader_seen": loader_pattern or None, "icd_seen": icd_pattern or None}
        self._start_s: float | None = None
        self._events: dict[str, dict[str, Any]] = {}
        self._source_status: dict[str, str | None] = {}
        self._details: dict[str, str] = {}
        self._main_pid: int | None = None
        self._pids: set[int] = set()
        for milestone, pattern in self._patterns.items():
            if pattern is None:
                self._details[milestone] = "no_pattern"
        if not any(self._patterns.values()):
            self._source_status["proc_maps"] = "not_configured"

    @property
    def closed(self) -> bool:
        """True once `exit` or `timeout` is recorded; later evidence is ignored."""
        return "exit" in self._events or "timeout" in self._events

    def start(self, now_s: float) -> None:
        if self._start_s is not None:
            raise TelemetryError("boot milestone tracker already started; use one tracker per launch")
        self._start_s = float(now_s)

    def confirm(self, milestone: str, *, source: str, now_s: float, device_mono_ns: int | None = None) -> bool:
        """Record the first positive evidence for `milestone`; returns whether it was recorded."""
        _require_boot_token("name", milestone, BOOT_MILESTONES)
        _require_boot_token("source", source, BOOT_MILESTONE_SOURCES[milestone])
        if device_mono_ns is not None and (isinstance(device_mono_ns, bool) or not isinstance(device_mono_ns, int)):
            raise TelemetryError("device_mono_ns must be an integer or None")
        if milestone == "timeout":
            return self.check_timeout(now_s)
        if self.check_timeout(now_s) or self.closed or milestone in self._events:
            return False
        self._record(milestone, source, now_s, device_mono_ns)
        return True

    def mark_source(self, source: str, unavailable_reason: str | None = None) -> None:
        """Set the latest status of one evidence source; no reason means it was readable."""
        _require_boot_token("source", source, BOOT_SOURCES)
        if unavailable_reason is not None:
            _require_boot_token("reason", unavailable_reason, BOOT_UNAVAILABLE_REASONS)
        if not self.closed:
            self._source_status[source] = unavailable_reason

    def check_timeout(self, now_s: float) -> bool:
        """Close the tracker if the deadline passed before `first_frame`; returns whether it did."""
        if self.closed or "first_frame" in self._events or self._elapsed(now_s) < self.timeout_s:
            return False
        self._record("timeout", "host_deadline", now_s, None)
        return True

    def _elapsed(self, now_s: float) -> float:
        if self._start_s is None:
            raise TelemetryError("boot milestone tracker not started")
        return max(0.0, float(now_s) - self._start_s)

    def _record(self, milestone: str, source: str, now_s: float, device_mono_ns: int | None) -> None:
        self._events[milestone] = {
            "milestone": milestone,
            "observed_s": round(self._elapsed(now_s), 3),
            "device_mono_ns": device_mono_ns,
            "source": source,
            "confidence": "confirmed",
        }

    def _indeterminate_reason(self, stage: str) -> str:
        if stage in self._details:
            return self._details[stage]
        polled = [self._source_status[s] for s in BOOT_MILESTONE_SOURCES[stage] if s in self._source_status]
        if not polled:
            return "not_polled"
        return "not_observed" if None in polled else "source_unavailable"

    def summary(self) -> dict[str, Any]:
        """Deterministic summary; `termination_reason` is None while the launch is still open."""
        confirmed = [s for s in BOOT_STAGES if s in self._events]
        last = confirmed[-1] if confirmed else None
        after_last = BOOT_STAGES[BOOT_STAGES.index(last) + 1 :] if last else BOOT_STAGES
        reason = next((t for t in ("exit", "timeout") if t in self._events), None)
        if reason is None and "first_frame" in self._events:
            reason = "completed"
        return {
            "schema": BOOT_MILESTONES_SCHEMA,
            "timeout_s": self.timeout_s,
            "last_confirmed": last,
            "next_unobserved": after_last[0] if after_last else None,
            "termination_reason": reason,
            "events": [
                dict(e)
                for e in sorted(
                    self._events.values(), key=lambda e: (e["observed_s"], BOOT_MILESTONES.index(e["milestone"]))
                )
            ],
            "unobserved": [
                {"milestone": s, "confidence": "indeterminate", "reason": self._indeterminate_reason(s)}
                for s in BOOT_STAGES
                if s not in self._events
            ],
            "unavailable_sources": [
                {"source": s, "reason": self._source_status[s]} for s in BOOT_SOURCES if self._source_status.get(s)
            ],
            "note": _BOOT_NOTE,
        }

    def observe(
        self,
        adb: Any,
        *,
        process_info: dict[str, Any],
        processes: Sequence[dict[str, Any]],
        frames: Sequence[tuple[float, str, Sequence[int]]],
        layer_readable: bool,
        correlator: DriverStatsCorrelator | None,
        session_start_mono_ns: int | None,
        cmd_timeout_s: float,
        time_fn: Callable[[], float],
    ) -> None:
        """Take one telemetry tick of evidence. Uses non-root reads only and stores no raw output."""
        if self.closed:
            return
        completed = "first_frame" in self._events

        ps_ok = process_info["status"] == "available"
        self.mark_source("ps", None if ps_ok else "query_failed")
        main_pid = min(
            (p["pid"] for p in processes if self.package in (p["name"], *p["args"].split()[:1])), default=None
        )
        if self._main_pid is None:
            self._main_pid = main_pid
        gone = ps_ok and self._main_pid is not None and main_pid != self._main_pid
        if ps_ok and self._main_pid is not None and not gone:
            # Includes same-UID processes, so re-parented guest processes keep their evidence.
            self._pids.update(process_info["pids"] or ())
        ps_now = time_fn()

        exit_ns: int | None = None
        if self._main_pid is not None and not completed:
            exit_ns = self._read_exit_ns(adb, session_start_mono_ns, cmd_timeout_s)

        # A frame polled in the same tick as an exit may belong to a relaunch: keep it only if the
        # device clock puts it before the exit. Frames go first, at their own poll time.
        frame_limit_ns = exit_ns if exit_ns is not None else (0 if gone else None)
        if not completed:
            self._observe_frames(frames, layer_readable, session_start_mono_ns, frame_limit_ns)

        if self._main_pid is not None:
            self.confirm("process_seen", source="ps", now_s=ps_now)
            if not gone and exit_ns is None and not completed:
                self._observe_maps(adb, time_fn)
            self._observe_driver(correlator, time_fn())
        elif correlator is None:
            self.mark_source("driver_stats", "not_enabled")

        if exit_ns is not None:
            self.confirm("exit", source="logcat", now_s=time_fn(), device_mono_ns=exit_ns)
        elif gone:
            self.confirm("exit", source="ps", now_s=time_fn())
        self.check_timeout(time_fn())

    def _read_exit_ns(self, adb: Any, session_start_mono_ns: int | None, cmd_timeout_s: float) -> int | None:
        if session_start_mono_ns is None:
            self.mark_source("logcat", "no_session_clock")
            return None
        ok, raw, _ = _run_shell(
            adb, "logcat", "-b", "main,system", "-v", "monotonic", "-d", "-t", str(_FAULT_SCAN_TAIL_LINES),
            "-s", "ActivityManager:I", "Zygote:I",
            timeout=cmd_timeout_s,
        )
        self.mark_source("logcat", None if ok else "query_failed")
        return find_process_exit_ns(raw, self.package, self._main_pid or 0, since_ns=session_start_mono_ns)

    def _observe_frames(
        self,
        frames: Sequence[tuple[float, str, Sequence[int]]],
        layer_readable: bool,
        session_start_mono_ns: int | None,
        limit_ns: int | None,
    ) -> None:
        if session_start_mono_ns is None:
            self.mark_source("surfaceflinger", "no_session_clock")
            return
        self.mark_source("surfaceflinger", None if layer_readable or frames else "no_readable_layer")
        owned_re = re.compile(rf"(?<![A-Za-z0-9_.]){re.escape(self.package)}(?![A-Za-z0-9_.])")
        for polled_s, layer, timestamps in frames:
            if layer.startswith(_IGNORED_LAYER_PREFIXES) or not owned_re.search(layer):
                self._details["first_frame"] = "layer_not_attributable"
                continue
            self._details.pop("first_frame", None)
            valid = [t for t in timestamps if t >= session_start_mono_ns and (limit_ns is None or t <= limit_ns)]
            if valid:
                self.confirm("first_frame", source="surfaceflinger", now_s=polled_s, device_mono_ns=min(valid))
                return

    def _observe_maps(self, adb: Any, time_fn: Callable[[], float]) -> None:
        wanted = {m: p for m, p in self._patterns.items() if p is not None and m not in self._events}
        if not wanted:
            return
        others = sorted(self._pids - {self._main_pid})
        readable = False
        denied = False
        details: dict[str, str] = {}
        for pid in [self._main_pid, *others][:_MAX_BOOT_MAPS_PIDS]:
            for milestone, pattern in wanted.items():
                if milestone in self._events:
                    continue
                try:
                    ev = check_maps(adb, self.package, pattern, pid=pid, evidence_mode=True)
                except Exception:  # a failed probe is missing evidence, never a telemetry failure
                    break
                if ev["source"] == "denied":
                    denied = True
                    break
                readable = True
                # A system driver mapped next to the loader contradicts "expected driver", not "loader mapped".
                if ev["verified"] or (milestone == "loader_seen" and ev["matched_paths"]):
                    self.confirm(milestone, source="proc_maps", now_s=time_fn())
                elif ev["contradictions"]:
                    details[milestone] = "contradictory_mapping"
                elif ev["fallback_detected"]:
                    details.setdefault(milestone, "fallback_mapped")
        self.mark_source("proc_maps", None if readable else ("access_denied" if denied else "query_failed"))
        for milestone in wanted:
            self._details.pop(milestone, None)
        self._details.update(details)

    def _observe_driver(self, correlator: DriverStatsCorrelator | None, now_s: float) -> None:
        if correlator is None:
            self.mark_source("driver_stats", "not_enabled")
            return
        first = correlator.first_activity(self._pids)
        row_ns, submit_ns = first["first_row_mono_ns"], first["first_submit_mono_ns"]
        self.mark_source("driver_stats", "no_rows_for_process" if row_ns is None else None)
        if row_ns is not None:
            self.confirm("icd_seen", source="driver_stats", now_s=now_s, device_mono_ns=row_ns)
        if submit_ns is not None:
            self.confirm("graphics_seen", source="driver_stats", now_s=now_s, device_mono_ns=submit_ns)


# ---------------------------------------------------------------------------
# Main Telemetry Session (~1 Hz timeline + refresh-scaled acquisition polling)
# ---------------------------------------------------------------------------


def _summarize_presentation_window(
    *,
    any_readable: bool,
    new_presents: int,
    deltas_ms: list[float],
    timestamps_ns: list[int],
    ring_truncated: bool,
    initial_fill_only: bool,
    window_elapsed_s: float,
    refresh_period_ns: int | None,
    refresh_hz: float | None,
    poll_interval_s: float,
    last_present_ns: int | None,
) -> dict[str, Any]:
    if not any_readable:
        return {
            "status": "unavailable",
            "refresh_period_ns": None,
            "refresh_hz": None,
            "poll_interval_s": poll_interval_s,
            "present_fps": None,
            "frame_time_p50_ms": None,
            "frame_time_p95_ms": None,
            "frame_time_p99_ms": None,
            "max_delta_ms": None,
            "last_present_ns": None,
            "new_presents": None,
            "ring_truncated": None,
        }

    sorted_deltas = sorted(deltas_ms)
    p50 = round(v, 3) if (v := _percentile(sorted_deltas, 50)) is not None else None
    p95 = round(v, 3) if (v := _percentile(sorted_deltas, 95)) is not None else None
    p99 = round(v, 3) if (v := _percentile(sorted_deltas, 99)) is not None else None
    max_delta = round(sorted_deltas[-1], 3) if sorted_deltas else None

    present_fps: float | None = None
    if new_presents == 0:
        present_fps = 0.0
    elif initial_fill_only or ring_truncated or window_elapsed_s <= 0:
        if len(timestamps_ns) >= 2 and timestamps_ns[-1] > timestamps_ns[0]:
            span_ns = timestamps_ns[-1] - timestamps_ns[0]
            present_fps = round((len(timestamps_ns) - 1) * 1e9 / span_ns, 2)
    else:
        present_fps = round(new_presents / window_elapsed_s, 2)

    return {
        "status": "available",
        "refresh_period_ns": refresh_period_ns,
        "refresh_hz": refresh_hz,
        "poll_interval_s": poll_interval_s,
        "present_fps": present_fps,
        "frame_time_p50_ms": p50,
        "frame_time_p95_ms": p95,
        "frame_time_p99_ms": p99,
        "max_delta_ms": max_delta,
        "last_present_ns": last_present_ns,
        "new_presents": new_presents,
        "ring_truncated": ring_truncated,
    }


def _format_telemetry_human(rec: dict[str, Any]) -> str:
    pres = rec.get("presentation") or {}
    proc = rec.get("process") or {}
    wd = rec.get("watchdog") or {}
    fps_s = f"{pres['present_fps']}" if pres.get("present_fps") is not None else "n/a"
    new_s = f"{pres['new_presents']}" if pres.get("new_presents") is not None else "n/a"
    p95_s = f"{pres['frame_time_p95_ms']}ms" if pres.get("frame_time_p95_ms") is not None else "n/a"
    rss_s = f"{round(proc['rss_kb'] / 1024.0, 1)}MB" if isinstance(proc.get("rss_kb"), int) else "n/a"
    wd_s = (
        f"paused({wd.get('pause_reason')})"
        if wd.get("paused")
        else (
            f"no_present={wd.get('no_present_s')}s"
            if wd.get("armed")
            else f"never_presented={wd.get('never_presented_s')}s"
        )
    )
    extra = ""
    rejected = ((rec.get("driver_stats") or {}).get("dropped") or {}).get("rejected_rows")
    if rejected:
        extra += f" drv_rejected={rejected}"
    if (scan := rec.get("fault_scan")) and (scan["status"] != "available" or scan["gaps"]):
        extra += f" fault_scan={scan['reason'] or 'gaps:' + str(scan['gaps'])}"
    if rec.get("fault_markers"):
        extra += " FAULT=" + ",".join(f"{m['id']}@{m['monotonic_s']}s" for m in rec["fault_markers"])
    return (
        f"ep={rec.get('measurement_epoch')} pkg={rec.get('package') or '?'} "
        f"layer={rec.get('layer_status')} fps={fps_s} new={new_s} p95={p95_s} "
        f"rss={rss_s} wd={wd_s}{extra}"
    )


def run_telemetry(
    adb: Any,
    *,
    out_dir: str | Path,
    package: str | None = None,
    surface_layer: str | None = None,
    duration_s: float | None = None,
    interval_s: float = DEFAULT_INTERVAL_S,
    stall_sec: float = DEFAULT_STALL_SEC,
    stall_followup_sec: float | None = DEFAULT_STALL_FOLLOWUP_SEC,
    no_screenshot: bool = False,
    cmd_timeout_s: float = DEFAULT_CMD_TIMEOUT_S,
    screenshot_timeout_s: float = DEFAULT_SCREENSHOT_TIMEOUT_S,
    thread_delta_window_s: float = DEFAULT_THREAD_DELTA_WINDOW_S,
    on_record: Callable[[dict[str, Any]], None] | None = None,
    driver_stats_correlator: DriverStatsCorrelator | None = None,
    driver_stats_lines_fn: Callable[[], Sequence[str]] | None = None,
    package_metadata: dict[str, Any] | None = None,
    session_start_mono_ns: int | None = None,
    clock_uncertainty_ms: float | None = None,
    enable_driver_stats: bool = False,
    signatures: Sequence[str | Path | dict[str, Any]] | None = None,
    boot_tracker: BootMilestoneTracker | None = None,
    time_fn: Callable[[], float] = time.monotonic,
    wall_time_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
    incident_sleep_fn: Callable[[float], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Run the telemetry acquisition and stall-watchdog loop, writing `<out_dir>/timeline.jsonl`.

    Setting `cancel_event` ends the loop early, including in the middle of a wait between polls.
    """
    explicit_pkg = _validate_package(package, adb)
    if interval_s <= 0:
        raise TelemetryError("interval must be > 0")
    if duration_s is not None and duration_s < 0:
        raise TelemetryError("duration must be >= 0")
    if stall_sec <= 0:
        raise TelemetryError("stall_sec must be > 0")
    if stall_followup_sec is not None and stall_followup_sec <= 0:
        raise TelemetryError("stall_followup_sec must be > 0")
    if boot_tracker is not None and boot_tracker.package != explicit_pkg:
        raise TelemetryError("boot_tracker needs `package` set to the same target package")
    sig_tables = load_signature_tables(signatures)

    dest_dir = Path(out_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    timeline_path = dest_dir / "timeline.jsonl"

    correlator = driver_stats_correlator
    eff_start_mono_ns = session_start_mono_ns
    eff_clock_unc_ms = clock_uncertainty_ms
    needs_clock = enable_driver_stats or correlator is not None or sig_tables or boot_tracker is not None
    if needs_clock and eff_start_mono_ns is None:
        clock_probe = read_session_start_mono_ns(adb, timeout_s=cmd_timeout_s, time_fn=time_fn)
        eff_start_mono_ns = clock_probe["session_start_mono_ns"]
        if eff_clock_unc_ms is None:
            eff_clock_unc_ms = clock_probe["clock_uncertainty_ms"]
    if correlator is None and enable_driver_stats:
        correlator = DriverStatsCorrelator(
            session_start_mono_ns=eff_start_mono_ns,
            clock_uncertainty_ms=eff_clock_unc_ms,
        )
    fault_scanner = FaultMarkerScanner(sig_tables, session_start_mono_ns=eff_start_mono_ns) if sig_tables else None

    if (
        package_metadata is not None
        or eff_start_mono_ns is not None
        or eff_clock_unc_ms is not None
        or correlator is not None
    ):
        header_payload = redact_obj(
            {
                "record_type": "header",
                "schema": TIMELINE_SCHEMA,
                "clock_domain": CLOCK_DOMAIN,
                "session_start_mono_ns": eff_start_mono_ns,
                "clock_uncertainty_ms": eff_clock_unc_ms,
                "driver_stats_tag": DRIVER_STATS_TAG if correlator is not None else None,
                "package_metadata": package_metadata,
            },
            adb,
        )
        _atomic_write_json(dest_dir / "header.json", header_payload)

    discoverer = SurfaceLayerDiscoverer(manual_layer=surface_layer)
    ring = PresentRingTracker()
    watchdog = StallWatchdog(stall_sec=stall_sec, stall_followup_sec=stall_followup_sec)
    incidents = IncidentCaptureManager(
        adb,
        out_dir=dest_dir,
        no_screenshot=no_screenshot,
        cmd_timeout_s=cmd_timeout_s,
        screenshot_timeout_s=screenshot_timeout_s,
        thread_delta_window_s=thread_delta_window_s,
        sleep_fn=incident_sleep_fn if incident_sleep_fn is not None else time.sleep,
        wall_time_fn=wall_time_fn,
    )

    preceding: deque[dict[str, Any]] = deque(maxlen=DEFAULT_PRECEDING_WINDOW)
    prev_threads: list[dict[str, Any]] = []
    emitted_count = 0
    incident_paths: list[str] = []

    start_mono = time_fn()
    last_emit_mono = start_mono
    boot_frames: list[tuple[float, str, list[int]]] = []
    if boot_tracker is not None:
        boot_tracker.start(start_mono)

    # Per-emit-window accumulators
    win_any_readable = False
    win_new_presents = 0
    win_deltas_ms: list[float] = []
    win_timestamps_ns: list[int] = []
    win_truncated = False
    win_initial_fills = 0
    win_readable_polls = 0
    win_layer_res: dict[str, Any] | None = None
    win_adb_ok = False
    win_fg_pkg: str | None = None
    win_screen_state = "unknown"

    def _reset_window() -> None:
        nonlocal win_any_readable, win_new_presents, win_deltas_ms, win_timestamps_ns
        nonlocal win_truncated, win_initial_fills, win_readable_polls
        win_any_readable = False
        win_new_presents = 0
        win_deltas_ms = []
        win_timestamps_ns = []
        win_truncated = False
        win_initial_fills = 0
        win_readable_polls = 0

    try:
        while cancel_event is None or not cancel_event.is_set():
            poll_mono = time_fn()
            adb_ok, fg_pkg, screen_state = _collect_app_and_screen(adb, timeout_s=cmd_timeout_s)
            win_adb_ok = adb_ok
            win_fg_pkg = fg_pkg
            win_screen_state = screen_state

            eff_package = explicit_pkg or fg_pkg
            layer_res = discoverer.resolve(
                adb,
                package=eff_package,
                timeout_s=cmd_timeout_s,
                allow_switch_probe=(win_new_presents == 0),
            )
            win_layer_res = layer_res
            if layer_res["epoch_changed"]:
                ring.reset()
                _reset_window()

            raw_lat = layer_res.get("raw_latency")
            if raw_lat is not None and layer_res["layer_status"] in ("active", "manual"):
                ingest = ring.ingest(raw_lat)
                if ingest["readable"]:
                    win_any_readable = True
                    win_readable_polls += 1
                    win_new_presents += int(ingest["new_presents"] or 0)
                    win_deltas_ms.extend(ingest["deltas_ms"])
                    win_timestamps_ns.extend(ingest["new_timestamps_ns"])
                    if boot_tracker is not None and ingest["new_timestamps_ns"]:
                        boot_frames.append((time_fn(), layer_res["layer"], ingest["new_timestamps_ns"]))
                    if ingest["ring_truncated"]:
                        win_truncated = True
                    if ingest["is_initial_fill"]:
                        win_initial_fills += 1

            now_mono = time_fn()
            elapsed_since_emit = now_mono - last_emit_mono
            total_elapsed = now_mono - start_mono
            poll_interval_s = compute_poll_interval_s(ring.last_refresh_hz, emit_interval_s=interval_s)

            should_emit = (
                emitted_count == 0
                or elapsed_since_emit >= interval_s - 1e-6
                or (duration_s is not None and total_elapsed >= duration_s - 1e-6)
            )

            if should_emit:
                emit_dt = elapsed_since_emit if emitted_count > 0 else 0.0
                if explicit_pkg is not None:
                    if win_fg_pkg is None:
                        fg_status = "unknown"
                    elif win_fg_pkg == explicit_pkg:
                        fg_status = "foreground"
                    else:
                        fg_status = "background"
                else:
                    fg_status = "foreground" if win_fg_pkg is not None else "unknown"

                layer_info = win_layer_res or {
                    "layer": None,
                    "layer_status": "unavailable",
                    "candidates": [],
                    "measurement_epoch": discoverer.measurement_epoch,
                    "manual_override": surface_layer is not None,
                    "adb_ok": False,
                }
                overall_adb_ok = bool(win_adb_ok and layer_info.get("adb_ok", True))

                presentation = _summarize_presentation_window(
                    any_readable=win_any_readable,
                    new_presents=win_new_presents,
                    deltas_ms=win_deltas_ms,
                    timestamps_ns=win_timestamps_ns,
                    ring_truncated=win_truncated,
                    initial_fill_only=(win_readable_polls > 0 and win_initial_fills == win_readable_polls),
                    window_elapsed_s=emit_dt if emit_dt > 0 else interval_s,
                    refresh_period_ns=ring.last_refresh_period_ns,
                    refresh_hz=ring.last_refresh_hz,
                    poll_interval_s=poll_interval_s,
                    last_present_ns=ring.last_present_ns,
                )

                process_info, prev_threads = _collect_process_and_threads(
                    adb, eff_package, prev_threads=prev_threads, timeout_s=cmd_timeout_s
                )
                processes = process_info.pop("_processes", None) or []
                memory_info = _collect_memory(adb, timeout_s=cmd_timeout_s)
                thermal_info = _collect_thermals(adb, timeout_s=cmd_timeout_s)

                wall_now = wall_time_fn()
                wd_step = watchdog.update(
                    dt_s=emit_dt,
                    new_presents=presentation["new_presents"],
                    presentation_available=(presentation["status"] == "available"),
                    foreground_status=fg_status,
                    screen_state=win_screen_state,
                    adb_ok=overall_adb_ok,
                    wall_time_s=wall_now,
                )

                statuses = [
                    presentation["status"],
                    process_info["status"],
                    memory_info["status"],
                    thermal_info["status"],
                ]
                if not overall_adb_ok or all(s == "unavailable" for s in statuses):
                    query_status = "unavailable"
                elif any(s == "unavailable" for s in statuses):
                    query_status = "partial"
                else:
                    query_status = "ok"

                record = redact_obj(
                    {
                        "schema": TIMELINE_SCHEMA,
                        "timestamp": round(wall_now, 3),
                        "iso_time": _utc_iso(wall_now),
                        "monotonic_s": round(max(0.0, now_mono - start_mono), 3),
                        "measurement_epoch": layer_info["measurement_epoch"],
                        "query_status": query_status,
                        "package": eff_package,
                        "foreground_package": win_fg_pkg,
                        "foreground_status": fg_status,
                        "screen_state": win_screen_state,
                        "surface_layer": layer_info["layer"],
                        "layer_status": layer_info["layer_status"],
                        "layer_candidates": list(layer_info["candidates"]),
                        "presentation": presentation,
                        "process": process_info,
                        "memory": memory_info,
                        "thermals": thermal_info,
                        "watchdog": wd_step["state"],
                        "incidents_triggered": [],
                    },
                    adb,
                )
                if correlator is not None:
                    if driver_stats_lines_fn is not None:
                        for ln in driver_stats_lines_fn():
                            correlator.ingest_line(ln, host_mono_s=now_mono)
                    elif enable_driver_stats:
                        drv_ok, drv_raw, _ = _run_shell(
                            adb,
                            "logcat",
                            "-v",
                            "monotonic",
                            "-d",
                            "-t",
                            "200",
                            "-s",
                            f"{DRIVER_STATS_TAG}:I",
                            timeout=cmd_timeout_s,
                        )
                        if drv_ok and drv_raw:
                            correlator.ingest_lines(drv_raw.splitlines(), host_mono_s=now_mono)
                    drv_snap = redact_obj(correlator.snapshot(now_host_mono_s=now_mono), adb)
                    record["driver_stats"] = drv_snap
                    if eff_clock_unc_ms is not None:
                        record["clock_uncertainty_ms"] = eff_clock_unc_ms
                if fault_scanner is not None:
                    record.update(redact_obj(fault_scanner.scan(adb, timeout_s=cmd_timeout_s), adb))
                if boot_tracker is not None:
                    boot_tracker.observe(
                        adb,
                        process_info=process_info,
                        processes=processes,
                        frames=boot_frames,
                        layer_readable=win_any_readable,
                        correlator=correlator,
                        session_start_mono_ns=eff_start_mono_ns,
                        cmd_timeout_s=cmd_timeout_s,
                        time_fn=time_fn,
                    )
                    boot_frames = []
                    record["boot_milestones"] = boot_tracker.summary()
                if package_metadata is not None:
                    record["package_metadata"] = redact_obj(package_metadata, adb)

                if cancel_event is not None and cancel_event.is_set():
                    break  # Queries cut short by the cancellation would read as a device failure.

                for trig in wd_step["triggers"]:
                    snapshot_window = list(preceding) + [record]
                    bpath = incidents.submit(
                        episode_id=trig["episode_id"],
                        stage=trig["stage"],
                        threshold_s=trig["threshold_s"],
                        no_present_s=trig["no_present_s"],
                        measurement_epoch=layer_info["measurement_epoch"],
                        package=eff_package,
                        surface_layer=layer_info["layer"],
                        layer_status=layer_info["layer_status"],
                        layer_candidates=list(layer_info["candidates"]),
                        manual_override=bool(layer_info.get("manual_override", False)),
                        preceding_timeline=snapshot_window,
                    )
                    bpath_str = redact_text(str(bpath), adb)
                    incident_paths.append(bpath_str)
                    record["incidents_triggered"].append(
                        {
                            "episode_id": trig["episode_id"],
                            "stage": trig["stage"],
                            "threshold_s": trig["threshold_s"],
                            "bundle_path": bpath_str,
                        }
                    )

                append_jsonl(timeline_path, record, adb=adb)
                preceding.append(record)
                emitted_count += 1
                last_emit_mono = now_mono
                _reset_window()

                if on_record is not None:
                    on_record(record)

            if duration_s is not None and (time_fn() - start_mono) >= duration_s - 1e-6:
                break

            next_emit_remaining = max(0.0, interval_s - (time_fn() - last_emit_mono))
            sleep_for = min(poll_interval_s, next_emit_remaining) if next_emit_remaining > 0 else poll_interval_s
            if duration_s is not None:
                dur_remaining = max(0.0, duration_s - (time_fn() - start_mono))
                if dur_remaining <= 0:
                    break
                sleep_for = min(sleep_for, dur_remaining)
            if sleep_for > 0:
                if cancel_event is not None:
                    cancel_event.wait(sleep_for)
                else:
                    sleep_fn(sleep_for)
    except KeyboardInterrupt:
        pass
    finally:
        completed_incidents = incidents.close(wait=True, timeout=30.0)

    return redact_obj(
        {
            "ok": True,
            "schema": TIMELINE_SCHEMA,
            "out_dir": str(dest_dir),
            "timeline_path": str(timeline_path),
            "records_emitted": emitted_count,
            "measurement_epoch": discoverer.measurement_epoch,
            "incidents_triggered": len(incident_paths),
            "incident_bundles": [c["bundle_path"] for c in completed_incidents],
            "incident_errors": incidents.errors,
            "driver_stats_rejected_rows": correlator.rejected_rows if correlator is not None else None,
            "fault_markers": fault_scanner.total if fault_scanner is not None else None,
            **({"boot_milestones": boot_tracker.summary()} if boot_tracker is not None else {}),
        },
        adb,
    )


# ---------------------------------------------------------------------------
# CLI registration & dispatch
# ---------------------------------------------------------------------------


def _add_telemetry_run_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--package", help="target Android package (defaults to foreground package)")
    parser.add_argument("--surface-layer", help="manual SurfaceFlinger layer name override")
    parser.add_argument("--out", metavar="DIR", help="output directory for timeline.jsonl and incidents/")
    parser.add_argument("--duration", type=float, metavar="SEC", help="optional capture duration in seconds")
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_S,
        metavar="SEC",
        help="timeline emission interval in seconds (default 1.0)",
    )
    parser.add_argument(
        "--stall-sec",
        type=float,
        default=DEFAULT_STALL_SEC,
        metavar="SEC",
        help="elapsed no-present seconds before emitting an incident bundle (default 15.0)",
    )
    parser.add_argument(
        "--stall-followup-sec",
        type=float,
        default=DEFAULT_STALL_FOLLOWUP_SEC,
        metavar="SEC",
        help="elapsed no-present seconds before capturing a follow-up bundle (default 60.0)",
    )
    parser.add_argument(
        "--no-screenshot",
        action="store_true",
        help="skip screenshot capture inside incident bundles",
    )
    parser.add_argument(
        "--driver-stats",
        action="store_true",
        help=f"ingest optional {DRIVER_STATS_TAG} JSON lines from logcat -v monotonic",
    )
    parser.add_argument(
        "--signatures",
        action="append",
        default=[],
        metavar="PATH.json",
        help="repeatable fault-signature JSON table; 'logcat' rule hits become timeline fault markers",
    )
    parser.add_argument("--icd-variant", choices=("baseline", "diagnostic", "unknown"), help="installed ICD variant")
    parser.add_argument("--icd-sha256", help="SHA-256 hex digest of installed ICD binary")
    parser.add_argument("--icd-path", help="local path to ICD binary to hash into run metadata")
    parser.add_argument("--meta-json", help="optional package meta.json path for run metadata")
    _add_optional_flag(parser, "--json", action="store_true", help="emit JSON output")


def register_telemetry_cli(sub: argparse._SubParsersAction, device_parent: argparse.ArgumentParser) -> None:
    tel = sub.add_parser(
        "telemetry",
        help="stream 1 Hz presentation cadence telemetry, stamp contact sheets, or open the local HUD",
        parents=[device_parent],
    )
    _add_telemetry_run_flags(tel)

    tel_sub = tel.add_subparsers(dest="telemetry_command", required=False)

    for name, desc in (
        ("run", "stream 1 Hz presentation cadence telemetry with auto-layer discovery and stall watchdog"),
        ("watch", "alias for `telemetry run`"),
    ):
        p_run = tel_sub.add_parser(name, help=desc, parents=[device_parent])
        _add_telemetry_run_flags(p_run)

    p_stamp = tel_sub.add_parser(
        "stamp",
        help="stamp captured frames and a contact sheet deterministically from a timeline JSONL (host-only)",
    )
    p_stamp.add_argument("--timeline", required=True, help="path to timeline.jsonl")
    p_stamp.add_argument("--frames-dir", required=True, help="directory of captured frames + sidecar JSON")
    p_stamp.add_argument("--out", required=True, help="output directory for stamped frames and contact sheet")
    p_stamp.add_argument("--header", help="optional header.json path")
    p_stamp.add_argument("--cols", type=int, default=4, help="contact sheet columns (default 4)")
    p_stamp.add_argument("--format", choices=("auto", "png", "ppm"), default="auto", help="output format")
    p_stamp.add_argument("--max-delta-s", type=float, default=2.0, help="max join window in seconds (default 2.0)")
    _add_optional_flag(p_stamp, "--json", action="store_true", help="emit JSON output")

    p_view = tel_sub.add_parser(
        "view",
        help="serve the thin local live/replay web-viewer HUD for a timeline JSONL (host-only)",
    )
    p_view.add_argument("timeline", help="path to timeline.jsonl")
    p_view.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    p_view.add_argument("--port", type=int, default=0, help="listen port (default 0 = ephemeral free port)")
    p_view.add_argument("--open", action="store_true", help="open HUD URL in default browser")
    _add_optional_flag(p_view, "--json", action="store_true", help="emit JSON output")


def handle_telemetry_host_cli(args: argparse.Namespace) -> int | None:
    """Handle host-only `telemetry stamp` and `telemetry view` subcommands without ADB.

    Returns `None` when `args` requires a device (`run`, `watch`, or flat `telemetry`).
    """
    subcmd = getattr(args, "telemetry_command", None)
    as_json = bool(getattr(args, "json", False))

    if subcmd == "stamp":
        from .stamp import stamp_frames_and_contact_sheet

        try:
            res = stamp_frames_and_contact_sheet(
                timeline_path=args.timeline,
                frames_dir=args.frames_dir,
                out_dir=args.out,
                header_path=getattr(args, "header", None),
                cols=int(getattr(args, "cols", 4)),
                output_format=str(getattr(args, "format", "auto")),
                max_delta_s=float(getattr(args, "max_delta_s", 2.0)),
            )
        except (OSError, ValueError, RuntimeError) as exc:
            if as_json:
                print(json.dumps({"ok": False, "error": str(exc)}))
            else:
                print(f"error: {exc}", file=sys.stderr)
            return 2
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            unplaced = len(res["unplaced_fault_markers"])
            note = f" unplaced_faults={unplaced}" if unplaced else ""
            print(f"stamped {res['frame_count']} frames -> {res['contact_sheet_path']} (sha256={res['contact_sheet_sha256'][:12]}){note}")
        return 0

    if subcmd == "view":
        from .telemetry_view import serve_telemetry_view

        return serve_telemetry_view(
            args.timeline,
            host=str(getattr(args, "host", "127.0.0.1")),
            port=int(getattr(args, "port", 0)),
            open_browser=bool(getattr(args, "open", False)),
            as_json=as_json,
        )

    return None


def handle_telemetry_cli(adb: Any, args: argparse.Namespace, device_dir: Path | None = None) -> int:
    as_json = bool(getattr(args, "json", False))

    if getattr(args, "out", None):
        out_dir = Path(args.out)
    else:
        stamp = dt.datetime.now(tz=dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
        base = device_dir if device_dir is not None else Path("runs/phone-lab-runs") / getattr(adb, "tag", "unknown")
        out_dir = base / "telemetry" / stamp

    pkg_meta = None
    if any(getattr(args, k, None) for k in ("icd_variant", "icd_sha256", "icd_path", "meta_json")):
        pkg_meta = build_package_metadata(
            variant=getattr(args, "icd_variant", None),
            icd_sha256=getattr(args, "icd_sha256", None),
            icd_path=getattr(args, "icd_path", None),
            meta_json_path=getattr(args, "meta_json", None),
        )

    def _terminate(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    prev_handler = None
    if threading.current_thread() is threading.main_thread():
        prev_handler = signal.signal(signal.SIGTERM, _terminate)

    def _emit_rec(rec: dict[str, Any]) -> None:
        if not as_json:
            print(_format_telemetry_human(rec), flush=True)

    try:
        summary = run_telemetry(
            adb,
            out_dir=out_dir,
            package=getattr(args, "package", None),
            surface_layer=getattr(args, "surface_layer", None),
            duration_s=getattr(args, "duration", None),
            interval_s=float(getattr(args, "interval", DEFAULT_INTERVAL_S)),
            stall_sec=float(getattr(args, "stall_sec", DEFAULT_STALL_SEC)),
            stall_followup_sec=float(getattr(args, "stall_followup_sec", DEFAULT_STALL_FOLLOWUP_SEC)),
            no_screenshot=bool(getattr(args, "no_screenshot", False)),
            enable_driver_stats=bool(getattr(args, "driver_stats", False)),
            signatures=list(getattr(args, "signatures", None) or []),
            package_metadata=pkg_meta,
            on_record=_emit_rec,
        )
        if as_json:
            print(json.dumps(summary, indent=2))
        return 0
    except (TelemetryError, FaultsError, ValueError) as exc:
        msg = redact_text(str(exc), adb)
        if as_json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 2
    finally:
        if prev_handler is not None:
            signal.signal(signal.SIGTERM, prev_handler)
