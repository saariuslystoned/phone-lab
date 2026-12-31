"""Unrooted Android vitals telemetry, thermal/power gates, and bench wrapper."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import inspect
import json
import math
import os
import re
import secrets
import shlex
import sys
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

from .adb import AdbError
from .handoff import OWNER_HANDOFF_EXIT_CODE, WAIT_USB_REPLUG, OwnerHandoff
from .journal import (
    CHECKPOINT_COMPLETED,
    CHECKPOINT_FAILED,
    CHECKPOINT_INTERRUPTED,
    MAX_STATE_CHECKS,
    WORKFLOW_COMPLETED,
    WORKFLOW_COOLDOWN_TIMEOUT,
    WORKFLOW_HOST_STALL,
    WORKFLOW_INTERRUPTED_TRANSPORT,
    WORKFLOW_LEASE_LOST,
    WORKFLOW_STAGE_FAILED,
    WORKFLOW_STAGE_TIMEOUT,
    WORKFLOW_THERMAL_ABORT,
    StageCheckpoint,
    StateCheck,
    _canonical_json,
    _checked_artifacts,
    _checked_block_position,
    _checkpoint_refusal,
    attach_stage_checkpoint,
    hashed_hardware_id,
    load_stage_checkpoints,
    record_state_checks,
    record_workflow_verdict,
    require_state_preconditions,
    resolve_device_role,
    sha256_file,
    validate_checkpoint_for_resume,
    write_stage_checkpoint,
)

DEFAULT_BUSY_PROCESSES = ("llama-bench", "llama-server", "dolphin", "winlator", "egggame")

_ADB_TLS_RE = re.compile(
    r"(?:adb-[A-Za-z0-9._-]+-)?_adb-tls-(?:connect|pairing)\._tcp(?:\.local\.?)?"
)
_TCP_HOSTPORT_RE = re.compile(
    r"\b(?!127\.)(?!0\.0\.0\.0)(?:25[0-5]|2[0-4]\d|[01]?\d\d?)"
    r"(?:\.(?:25[0-5]|2[0-4]\d|[01]?\d\d?)){3}:\d+\b"
)
_SERIAL_INLINE_RE = re.compile(
    r"(?:(?<=\badb\s-s\s)|(?<=\bANDROID_SERIAL=)|(?<=adb: device '))([^\s'\"]+)"
)
_PROP_SERIAL_RE = re.compile(
    r"(\[(?:ro\.serialno|ro\.boot\.serialno|persist\.sys\.serialno)\]:\s*\[)([^\]]*)(\])"
)

_SHELL_META_RE = re.compile(r"[;&|`$><\\()\[\]{}*?~!\n\r\t'\"]")
_HEX_MASK_RE = re.compile(r"^0x[0-9a-fA-F]{1,16}$")
_HEX_LETTERS_RE = re.compile(r"^[0-9a-fA-F]*[a-fA-F][0-9a-fA-F]*$")
_CPU_LIST_RE = re.compile(r"^\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*$")

_BATTERY_STATUS_INT = {
    1: "Unknown",
    2: "Charging",
    3: "Discharging",
    4: "Not charging",
    5: "Full",
}

_THERMAL_TYPE_MAP = {
    0: "CPU",
    1: "GPU",
    2: "BATTERY",
    3: "SKIN",
    4: "USB_PORT",
    5: "POWER_AMPLIFIER",
    6: "BCL_VOLTAGE",
    7: "BCL_CURRENT",
    8: "BCL_PERCENTAGE",
    9: "NPU",
    10: "TPU",
}

_TEMP_RE = re.compile(
    r"Temperature\{mValue=([^,]+),\s*mType=(-?\d+),\s*mName=([^,]+),\s*mStatus=(-?\d+)\}"
)
_COOLING_RE = re.compile(
    r"CoolingDevice\{mValue=(-?\d+),\s*mType=(-?\d+),\s*mName=([^}]+)\}"
)
_SOC_NAME_RE = re.compile(
    r"(?:^|[^a-z])(cpu|gpu|soc|big|mid|little|cluster|npu|tpu|aur|isp|gxp|apu)(?:[^a-z]|$)", re.I
)
_BATTERY_NAME_RE = re.compile(r"(?:^|[^a-z])(battery|batt)(?:[^a-z]|$)", re.I)
_SKIN_NAME_RE = re.compile(r"(?:^|[^a-z])(skin|virtual-skin|quiet_therm|xo_therm)(?:[^a-z]|$)", re.I)
_GPU_DEVFREQ_RE = re.compile(r"(gpu|mali|kgsl|adreno|pvr|rgx|g3d)", re.I)

_INT64_SENTINEL = 9_223_372_036_854_775_807


class VitalsError(Exception):
    """Vitals collection or configuration error."""


class VitalsGateError(VitalsError):
    """Fail-closed gate failure carrying the CLI exit code."""

    def __init__(self, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def redact_text(text: str, adb: Any = None) -> str:
    """Scrub device serials, TCP ip:port targets, and _adb-tls-* strings."""
    if not text:
        return text
    if adb is not None and hasattr(adb, "redact"):
        text = adb.redact(text)
    text = _ADB_TLS_RE.sub("<wireless-serial>", text)
    text = _TCP_HOSTPORT_RE.sub("<tcp-serial>", text)
    text = _SERIAL_INLINE_RE.sub("<serial>", text)
    text = _PROP_SERIAL_RE.sub(r"\1<serial>\3", text)
    return text


def redact_obj(val: Any, adb: Any = None) -> Any:
    """Recursively redact all string values inside nested dicts/lists."""
    if isinstance(val, str):
        return redact_text(val, adb)
    if isinstance(val, dict):
        return {redact_text(str(k), adb) if isinstance(k, str) else k: redact_obj(v, adb) for k, v in val.items()}
    if isinstance(val, list):
        return [redact_obj(v, adb) for v in val]
    if isinstance(val, tuple):
        return [redact_obj(v, adb) for v in val]
    return val


def _parse_int(val: str | None) -> int | None:
    if val is None:
        return None
    s = val.strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _parse_float(val: str | None) -> float | None:
    if val is None:
        return None
    s = val.strip()
    if not s:
        return None
    try:
        num = float(s)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def _percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = idx - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def parse_battery(dumpsys_text: str = "", sysfs_map: dict[str, str] | None = None) -> dict:
    """Parse `dumpsys battery` and `/sys/class/power_supply/*` readings."""
    sysfs = sysfs_map or {}
    ds: dict[str, str] = {}
    for line in dumpsys_text.splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        ds[key.strip().lower()] = val.strip()

    def _bool_ds(name: str) -> bool | None:
        v = ds.get(name)
        if v is None:
            return None
        low = v.lower()
        if low == "true":
            return True
        if low == "false":
            return False
        return None

    ac_powered = _bool_ds("ac powered")
    usb_powered = _bool_ds("usb powered")
    wireless_powered = _bool_ds("wireless powered")

    supplies: dict[str, dict[str, Any]] = {}
    prefix = "/sys/class/power_supply/"
    for path, raw_val in sysfs.items():
        if not path.startswith(prefix):
            continue
        rest = path[len(prefix):]
        parts = rest.split("/", 1)
        if len(parts) != 2:
            continue
        sup_name, attr = parts
        entry = supplies.setdefault(sup_name, {"type": None, "online": None})
        if attr == "type":
            entry["type"] = raw_val.strip() or None
        elif attr == "online":
            entry["online"] = _parse_int(raw_val)

    # Sysfs battery attributes preferred; fallback to dumpsys battery when missing
    bat_base = "/sys/class/power_supply/battery/"
    status = (sysfs.get(bat_base + "status") or "").strip() or None
    if status is None:
        ds_status = _parse_int(ds.get("status"))
        if ds_status is not None:
            status = _BATTERY_STATUS_INT.get(ds_status, str(ds_status))

    voltage_uv = _parse_int(sysfs.get(bat_base + "voltage_now"))
    if voltage_uv is None:
        ds_mv = _parse_int(ds.get("voltage"))
        if ds_mv is not None:
            voltage_uv = ds_mv * 1000

    current_ua = _parse_int(sysfs.get(bat_base + "current_now"))
    charge_counter_uah = _parse_int(sysfs.get(bat_base + "charge_counter"))
    if charge_counter_uah is None:
        charge_counter_uah = _parse_int(ds.get("charge counter"))

    temp_c: float | None = None
    raw_temp = _parse_float(sysfs.get(bat_base + "temp"))
    if raw_temp is not None:
        temp_c = round(raw_temp / 10.0, 2)
    else:
        ds_temp = _parse_float(ds.get("temperature"))
        if ds_temp is not None:
            temp_c = round(ds_temp / 10.0, 2)

    usb_online = _parse_int(sysfs.get("/sys/class/power_supply/usb/online"))
    if usb_online is None:
        for sup_name, info in supplies.items():
            sup_type = (info.get("type") or "").upper()
            if sup_type.startswith("USB") or sup_name.lower() == "usb":
                if info.get("online") is not None:
                    usb_online = info["online"]
                    break
    if usb_online is None and usb_powered is not None:
        usb_online = 1 if usb_powered else 0

    level_pct = _parse_int(ds.get("level"))
    is_discharging = isinstance(status, str) and status.lower() == "discharging"
    power_mw: float | None = None
    if is_discharging and voltage_uv is not None and current_ua is not None:
        power_mw = round(voltage_uv * abs(current_ua) / 1e9, 4)

    any_external_online = any(
        info.get("online") == 1
        for sup_name, info in supplies.items()
        if sup_name.lower() != "battery" and (info.get("type") or "").lower() != "battery"
    )
    unplugged_valid = bool(
        usb_online == 0
        and is_discharging
        and ac_powered is not True
        and wireless_powered is not True
        and not any_external_online
    )

    return {
        "status": status,
        "level_pct": level_pct,
        "voltage_uv": voltage_uv,
        "current_ua": current_ua,
        "charge_counter_uah": charge_counter_uah,
        "temp_c": temp_c,
        "usb_online": usb_online,
        "ac_powered": ac_powered,
        "usb_powered": usb_powered,
        "wireless_powered": wireless_powered,
        "supplies": supplies,
        "power_mw": power_mw,
        "unplugged_valid": unplugged_valid,
    }


def _sample_ts(sample: dict) -> float | None:
    for key in ("timestamp", "ts", "ts_epoch"):
        val = sample.get(key)
        if isinstance(val, (int, float)) and math.isfinite(val):
            return float(val)
    return None


def _battery_section(sample: dict) -> dict:
    bat = sample.get("battery")
    return bat if isinstance(bat, dict) else sample


def compute_energy_delta(start: dict, end: dict) -> dict:
    """Compute duration, charge delta, coulomb-counter net_mj, and power-based estimated_mj."""
    t0 = _sample_ts(start)
    t1 = _sample_ts(end)
    duration_s = round(max(0.0, t1 - t0), 6) if (t0 is not None and t1 is not None) else None

    b0 = _battery_section(start)
    b1 = _battery_section(end)

    c0 = b0.get("charge_counter_uah")
    c1 = b1.get("charge_counter_uah")
    delta_charge_uah: int | None = None
    if isinstance(c0, (int, float)) and isinstance(c1, (int, float)):
        delta_charge_uah = int(c1 - c0)

    v_vals = [v for v in (b0.get("voltage_uv"), b1.get("voltage_uv")) if isinstance(v, (int, float))]
    avg_v_uv = sum(v_vals) / len(v_vals) if v_vals else None

    net_mj: float | None = None
    if delta_charge_uah is not None and avg_v_uv is not None:
        # 1 uAh * 1 uV = 3.6e-6 mJ; drained charge (c0 - c1) yields positive consumed energy.
        drained_uah = -delta_charge_uah
        net_mj = round(drained_uah * avg_v_uv * 3.6e-6, 4)

    p_vals = [p for p in (b0.get("power_mw"), b1.get("power_mw")) if isinstance(p, (int, float))]
    estimated_mj: float | None = None
    if p_vals and duration_s is not None:
        avg_power_mw = sum(p_vals) / len(p_vals)
        estimated_mj = round(avg_power_mw * duration_s, 4)

    return {
        "duration_s": duration_s,
        "delta_charge_uah": delta_charge_uah,
        "net_mj": net_mj,
        "estimated_mj": estimated_mj,
    }


def _classify_thermal_role(name: str, type_id: int | None) -> str:
    if type_id == 2:
        return "battery"
    if type_id == 3:
        return "skin"
    if type_id in (0, 1, 9, 10):
        return "soc"
    if _BATTERY_NAME_RE.search(name):
        return "battery"
    if _SKIN_NAME_RE.search(name):
        return "skin"
    if _SOC_NAME_RE.search(name):
        return "soc"
    return "other"


def parse_thermalservice(text: str) -> dict:
    """Parse `dumpsys thermalservice`, preferring HAL temperatures over cached ones."""
    status: int | None = None
    hal_temps: dict[tuple[str, int], dict] = {}
    cached_temps: dict[tuple[str, int], dict] = {}
    cooling_devices: list[dict] = []
    suspended_sensors: list[str] = []

    section = "root"
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("Thermal Status:"):
            status = _parse_int(line.split(":", 1)[1])
            continue
        if line.startswith("Cached temperatures:"):
            section = "cached"
            continue
        if line.startswith("Current temperatures from HAL:"):
            section = "hal"
            continue
        if line.startswith("Current cooling devices from HAL:"):
            section = "cooling"
            continue
        if line.startswith("Temperature static thresholds") or line.startswith("HAL connection:"):
            section = "other"
            continue

        m_temp = _TEMP_RE.search(line)
        if m_temp and section in ("hal", "cached"):
            raw_val, raw_type, name, raw_status = m_temp.groups()
            name = name.strip()
            t_id = int(raw_type)
            t_status = int(raw_status)
            val = _parse_float(raw_val)
            if val is None or val < -50.0 or val > 200.0:
                suspended_sensors.append(name)
                continue
            entry = {
                "name": name,
                "type_id": t_id,
                "type": _THERMAL_TYPE_MAP.get(t_id, f"TYPE_{t_id}"),
                "temp_c": round(val, 2),
                "status": t_status,
                "source": section,
                "role": _classify_thermal_role(name, t_id),
            }
            target = hal_temps if section == "hal" else cached_temps
            target[(name, t_id)] = entry
            continue

        m_cool = _COOLING_RE.search(line)
        if m_cool:
            raw_val, raw_type, name = m_cool.groups()
            t_id = int(raw_type)
            cooling_devices.append({
                "name": name.strip(),
                "type_id": t_id,
                "type": _THERMAL_TYPE_MAP.get(t_id, f"TYPE_{t_id}"),
                "value": int(raw_val),
            })

    merged: dict[tuple[str, int], dict] = {}
    merged.update(cached_temps)
    merged.update(hal_temps)  # HAL preferred over cached
    zones = list(merged.values())

    return {
        "status": status,
        "zones": zones,
        "cooling_devices": cooling_devices,
        "suspended_sensors": sorted(set(suspended_sensors)),
    }


def parse_thermal_zones(sysfs_map: dict[str, str]) -> list[dict]:
    """Parse `/sys/class/thermal/thermal_zone*/{type,temp}` into normalized zone entries."""
    prefix = "/sys/class/thermal/"
    raw_zones: dict[str, dict[str, str]] = {}
    for path, val in sysfs_map.items():
        if not path.startswith(prefix):
            continue
        rest = path[len(prefix):]
        parts = rest.split("/", 1)
        if len(parts) != 2 or not parts[0].startswith("thermal_zone"):
            continue
        raw_zones.setdefault(parts[0], {})[parts[1]] = val

    out: list[dict] = []
    for zone_dir in sorted(raw_zones):
        attrs = raw_zones[zone_dir]
        name = (attrs.get("type") or zone_dir).strip()
        raw_temp = _parse_float(attrs.get("temp"))
        if raw_temp is None:
            continue
        temp_c = raw_temp / 1000.0 if abs(raw_temp) > 200.0 else raw_temp
        if temp_c < -50.0 or temp_c > 200.0:
            continue
        out.append({
            "name": name,
            "zone": zone_dir,
            "temp_c": round(temp_c, 2),
            "source": "sysfs",
            "role": _classify_thermal_role(name, None),
        })
    return out


def _combine_thermals(
    thermalservice_text: str,
    sysfs_map: dict[str, str],
    battery_temp_c: float | None = None,
) -> dict:
    ts = parse_thermalservice(thermalservice_text) if thermalservice_text else {
        "status": None,
        "zones": [],
        "cooling_devices": [],
        "suspended_sensors": [],
    }
    sysfs_zones = parse_thermal_zones(sysfs_map)

    all_zones = list(ts["zones"])
    seen_names = {z["name"].casefold() for z in all_zones}
    for sz in sysfs_zones:
        if sz["name"].casefold() not in seen_names:
            all_zones.append(sz)

    soc_temps = [z["temp_c"] for z in all_zones if z["role"] == "soc"]
    bat_temps = [z["temp_c"] for z in all_zones if z["role"] == "battery"]
    skin_temps = [z["temp_c"] for z in all_zones if z["role"] == "skin"]

    max_soc_c = max(soc_temps) if soc_temps else None
    battery_c = bat_temps[0] if bat_temps else battery_temp_c
    skin_c = max(skin_temps) if skin_temps else None

    return {
        "status": ts["status"],
        "max_soc_c": max_soc_c,
        "battery_c": battery_c,
        "skin_c": skin_c,
        "zones": all_zones,
        "cooling_devices": ts["cooling_devices"],
        "suspended_sensors": ts["suspended_sensors"],
    }


def parse_surfaceflinger_latency(text: str) -> dict:
    """Parse `dumpsys SurfaceFlinger --latency [layer]` output."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return {
            "readable": False,
            "refresh_period_ns": None,
            "refresh_hz": None,
            "frame_count": 0,
            "missed_frames": 0,
            "fps_avg": None,
            "frame_time_p50_ms": None,
            "frame_time_p95_ms": None,
            "frame_time_p99_ms": None,
        }

    refresh_period_ns = _parse_int(lines[0])
    if refresh_period_ns is None or refresh_period_ns <= 0:
        return {
            "readable": False,
            "refresh_period_ns": None,
            "refresh_hz": None,
            "frame_count": 0,
            "missed_frames": 0,
            "fps_avg": None,
            "frame_time_p50_ms": None,
            "frame_time_p95_ms": None,
            "frame_time_p99_ms": None,
        }

    frames: list[tuple[int, int, int]] = []
    for ln in lines[1:]:
        parts = ln.split()
        if len(parts) != 3:
            continue
        desired = _parse_int(parts[0])
        actual = _parse_int(parts[1])
        ready = _parse_int(parts[2])
        if desired is None or actual is None or ready is None:
            continue
        if actual <= 0 or actual >= _INT64_SENTINEL:
            continue
        frames.append((desired, actual, ready))

    missed = 0
    deltas_ms: list[float] = []
    for idx, (desired, actual, _ready) in enumerate(frames):
        if desired > 0 and (actual - desired) > (refresh_period_ns * 0.5):
            missed += 1
        elif idx > 0:
            delta_ns = actual - frames[idx - 1][1]
            if delta_ns > (refresh_period_ns * 1.5):
                missed += 1
        if idx > 0:
            delta_ns = actual - frames[idx - 1][1]
            if delta_ns > 0:
                deltas_ms.append(delta_ns / 1e6)

    fps_avg: float | None = None
    if len(frames) >= 2:
        span_ns = frames[-1][1] - frames[0][1]
        if span_ns > 0:
            fps_avg = round((len(frames) - 1) * 1e9 / span_ns, 2)

    deltas_sorted = sorted(deltas_ms)
    return {
        "readable": True,
        "refresh_period_ns": refresh_period_ns,
        "refresh_hz": round(1e9 / refresh_period_ns, 2),
        "frame_count": len(frames),
        "missed_frames": missed,
        "fps_avg": fps_avg,
        "frame_time_p50_ms": round(p, 3) if (p := _percentile(deltas_sorted, 50)) is not None else None,
        "frame_time_p95_ms": round(p, 3) if (p := _percentile(deltas_sorted, 95)) is not None else None,
        "frame_time_p99_ms": round(p, 3) if (p := _percentile(deltas_sorted, 99)) is not None else None,
    }


def parse_gfxinfo_framestats(text: str, refresh_period_ns: int | None = None) -> dict:
    """Parse `dumpsys gfxinfo <pkg> framestats` summary percentiles + PROFILEDATA CSV."""
    total_frames = _parse_int(m.group(1)) if (m := re.search(r"Total frames rendered:\s*(\d+)", text)) else None
    janky_frames = None
    jank_pct = None
    m_jank = re.search(r"Janky frames:\s*(\d+)\s*\(([\d.]+)%\)", text)
    if m_jank:
        janky_frames = int(m_jank.group(1))
        jank_pct = float(m_jank.group(2))

    summary_pcts: dict[str, float | None] = {}
    for pct_label, key in (("50th", "p50_ms"), ("90th", "p90_ms"), ("95th", "p95_ms"), ("99th", "p99_ms")):
        m_p = re.search(rf"^\s*{pct_label}\s+percentile:\s*([\d.]+)\s*ms", text, re.M)
        summary_pcts[key] = float(m_p.group(1)) if m_p else None

    frame_budget_ms = (refresh_period_ns / 1e6) if (refresh_period_ns and refresh_period_ns > 0) else (1000.0 / 60.0)

    durations_ms: list[float] = []
    lines = text.splitlines()
    in_csv = False
    col_idx: dict[str, int] = {}

    for raw in lines:
        line = raw.strip()
        if line == "---PROFILEDATA---":
            if not in_csv:
                in_csv = True
                col_idx = {}
                continue
            break
        if not in_csv or not line:
            continue
        cols = [c.strip() for c in line.rstrip(",").split(",")]
        if not col_idx:
            if "IntendedVsync" in cols and "FrameCompleted" in cols:
                col_idx = {name: i for i, name in enumerate(cols)}
                continue
            # Fallback if header is absent
            col_idx = {"Flags": 0, "IntendedVsync": 1, "FrameCompleted": 13}

        idx_intended = col_idx.get("IntendedVsync")
        idx_completed = col_idx.get("FrameCompleted")
        if idx_intended is None or idx_completed is None:
            continue
        if max(idx_intended, idx_completed) >= len(cols):
            continue
        intended = _parse_int(cols[idx_intended])
        completed = _parse_int(cols[idx_completed])
        if intended is None or completed is None:
            continue
        if intended <= 0 or completed <= 0 or completed >= _INT64_SENTINEL or completed < intended:
            continue
        durations_ms.append((completed - intended) / 1e6)

    sorted_d = sorted(durations_ms)
    csv_jank = sum(1 for d in durations_ms if d > frame_budget_ms)
    csv_total = len(durations_ms)
    csv_jank_pct = round((csv_jank / csv_total) * 100.0, 2) if csv_total > 0 else None

    return {
        "summary": {
            "total_frames": total_frames,
            "janky_frames": janky_frames,
            "jank_pct": jank_pct,
            **summary_pcts,
        },
        "profiledata": {
            "total_frames": csv_total,
            "janky_frames": csv_jank,
            "jank_pct": csv_jank_pct,
            "frame_budget_ms": round(frame_budget_ms, 3),
            "p50_ms": round(p, 3) if (p := _percentile(sorted_d, 50)) is not None else None,
            "p90_ms": round(p, 3) if (p := _percentile(sorted_d, 90)) is not None else None,
            "p95_ms": round(p, 3) if (p := _percentile(sorted_d, 95)) is not None else None,
            "p99_ms": round(p, 3) if (p := _percentile(sorted_d, 99)) is not None else None,
        },
    }


def parse_devfreq(sysfs_map: dict[str, str]) -> dict:
    """Parse `/sys/class/devfreq/*/{cur_freq,max_freq,min_freq}`."""
    prefix = "/sys/class/devfreq/"
    devices: dict[str, dict[str, Any]] = {}
    for path, raw_val in sysfs_map.items():
        if not path.startswith(prefix):
            continue
        rest = path[len(prefix):]
        parts = rest.split("/", 1)
        if len(parts) != 2:
            continue
        dev_name, attr = parts
        if attr not in ("cur_freq", "max_freq", "min_freq"):
            continue
        val = _parse_int(raw_val)
        if val is None:
            continue
        entry = devices.setdefault(
            dev_name,
            {
                "name": dev_name,
                "is_gpu": bool(_GPU_DEVFREQ_RE.search(dev_name)),
                "cur_freq": None,
                "max_freq": None,
                "min_freq": None,
            },
        )
        entry[attr] = val

    entries = [devices[k] for k in sorted(devices)]
    gpu_entries = [e for e in entries if e["is_gpu"]]
    primary = gpu_entries[0] if gpu_entries else None
    gpu_summary: dict[str, Any] | None = None
    if primary is not None:
        cur_f = primary.get("cur_freq")
        max_f = primary.get("max_freq")
        min_f = primary.get("min_freq")
        gpu_summary = {
            "device": primary["name"],
            "cur_freq": cur_f,
            "max_freq": max_f,
            "min_freq": min_f,
            "cur_mhz": round(cur_f / 1e6, 2) if cur_f is not None else None,
            "max_mhz": round(max_f / 1e6, 2) if max_f is not None else None,
            "at_max": bool(cur_f is not None and max_f is not None and max_f > 0 and cur_f >= max_f),
        }
    return {"devices": entries, "gpu": gpu_summary}


def parse_loadavg(text: str) -> dict:
    """Parse `/proc/loadavg`."""
    parts = text.strip().split()
    if len(parts) < 4:
        return {"load_1m": None, "load_5m": None, "load_15m": None, "running_threads": None, "total_threads": None}
    running = None
    total = None
    if "/" in parts[3]:
        r_s, t_s = parts[3].split("/", 1)
        running = _parse_int(r_s)
        total = _parse_int(t_s)
    return {
        "load_1m": _parse_float(parts[0]),
        "load_5m": _parse_float(parts[1]),
        "load_15m": _parse_float(parts[2]),
        "running_threads": running,
        "total_threads": total,
    }


def parse_meminfo(text: str) -> dict:
    """Parse `/proc/meminfo` (values reported in kB and MB)."""
    fields: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        num_str = rest.strip().split()[0] if rest.strip() else ""
        val = _parse_int(num_str)
        if val is not None:
            fields[key.strip()] = val

    total_kb = fields.get("MemTotal")
    free_kb = fields.get("MemFree")
    avail_kb = fields.get("MemAvailable")
    used_mb = round((total_kb - avail_kb) / 1024.0, 2) if (total_kb is not None and avail_kb is not None) else None
    return {
        "mem_total_kb": total_kb,
        "mem_free_kb": free_kb,
        "mem_available_kb": avail_kb,
        "buffers_kb": fields.get("Buffers"),
        "cached_kb": fields.get("Cached"),
        "swap_total_kb": fields.get("SwapTotal"),
        "swap_free_kb": fields.get("SwapFree"),
        "mem_used_mb": used_mb,
    }


_SYSFS_PROC_PROBE = (
    'for f in /sys/class/power_supply/battery/current_now '
    '/sys/class/power_supply/battery/voltage_now '
    '/sys/class/power_supply/battery/charge_counter '
    '/sys/class/power_supply/battery/status '
    '/sys/class/power_supply/battery/temp '
    '/sys/class/power_supply/usb/online; do '
    '[ -r "$f" ] && echo "FILE:$f=$(head -n 1 "$f" 2>/dev/null)"; done; '
    'for d in /sys/class/power_supply/*; do [ -d "$d" ] || continue; '
    'for k in type online; do [ -r "$d/$k" ] && echo "FILE:$d/$k=$(head -n 1 "$d/$k" 2>/dev/null)"; done; done; '
    'for d in /sys/class/thermal/thermal_zone*; do [ -d "$d" ] || continue; '
    'for k in type temp; do [ -r "$d/$k" ] && echo "FILE:$d/$k=$(head -n 1 "$d/$k" 2>/dev/null)"; done; done; '
    'for d in /sys/class/devfreq/*; do [ -d "$d" ] || continue; '
    'for k in cur_freq max_freq min_freq; do [ -r "$d/$k" ] && echo "FILE:$d/$k=$(head -n 1 "$d/$k" 2>/dev/null)"; done; done; '
    'echo "===LOADAVG==="; [ -r /proc/loadavg ] && cat /proc/loadavg 2>/dev/null; '
    'echo "===MEMINFO==="; [ -r /proc/meminfo ] && head -n 20 /proc/meminfo 2>/dev/null'
)


def _parse_probe_output(text: str) -> tuple[dict[str, str], str, str]:
    sysfs_map: dict[str, str] = {}
    loadavg_lines: list[str] = []
    meminfo_lines: list[str] = []
    section = "sysfs"
    for line in text.splitlines():
        if line == "===LOADAVG===":
            section = "loadavg"
            continue
        if line == "===MEMINFO===":
            section = "meminfo"
            continue
        if section == "sysfs" and line.startswith("FILE:") and "=" in line:
            path, val = line[5:].split("=", 1)
            sysfs_map[path] = val
        elif section == "loadavg":
            loadavg_lines.append(line)
        elif section == "meminfo":
            meminfo_lines.append(line)
    return sysfs_map, "\n".join(loadavg_lines), "\n".join(meminfo_lines)


def _safe_shell(adb: Any, *args: str, timeout: float = 15) -> str:
    try:
        return adb.shell(*args, timeout=timeout)
    except Exception:
        return ""


def collect_vitals(adb: Any, *, package: str | None = None, surface_layer: str | None = None) -> dict:
    """Collect an unrooted ADB telemetry snapshot (battery, thermals, frames, GPU freq, load/mem)."""
    now = time.time()
    iso_time = dt.datetime.fromtimestamp(now, tz=dt.timezone.utc).isoformat(timespec="seconds")

    dumpsys_bat = _safe_shell(adb, "dumpsys", "battery")
    dumpsys_therm = _safe_shell(adb, "dumpsys", "thermalservice")
    probe_raw = _safe_shell(adb, _SYSFS_PROC_PROBE + "; true")
    sysfs_map, loadavg_raw, meminfo_raw = _parse_probe_output(probe_raw)

    sf_args: list[str] = ["dumpsys", "SurfaceFlinger", "--latency"]
    if surface_layer:
        sf_args.append(shlex.quote(surface_layer))
    sf_raw = _safe_shell(adb, *sf_args)

    battery = parse_battery(dumpsys_bat, sysfs_map)
    thermals = _combine_thermals(dumpsys_therm, sysfs_map, battery_temp_c=battery.get("temp_c"))
    surfaceflinger = parse_surfaceflinger_latency(sf_raw)

    gfxinfo = None
    if package:
        if _SHELL_META_RE.search(package):
            raise VitalsError(f"invalid package name: {redact_text(package, adb)}")
        gfx_raw = _safe_shell(adb, "dumpsys", "gfxinfo", package, "framestats")
        if gfx_raw:
            gfxinfo = parse_gfxinfo_framestats(gfx_raw, refresh_period_ns=surfaceflinger.get("refresh_period_ns"))

    devfreq = parse_devfreq(sysfs_map)
    loadavg = parse_loadavg(loadavg_raw)
    meminfo = parse_meminfo(meminfo_raw)

    record = {
        "timestamp": now,
        "iso_time": iso_time,
        "package": package,
        "surface_layer": surface_layer,
        "battery": battery,
        "thermals": thermals,
        "frames": {
            "surfaceflinger": surfaceflinger,
            "gfxinfo": gfxinfo,
        },
        "gpu_freq": devfreq["gpu"],
        "devfreq": devfreq["devices"],
        "loadavg": loadavg,
        "meminfo": meminfo,
    }
    return redact_obj(record, adb)


def wait_for_cool(
    adb: Any,
    *,
    max_soc_c: float | None,
    max_battery_c: float | None = 38.0,
    timeout_s: float = 300.0,
    poll_interval_s: float = 5.0,
    log_path: str | Path | None = None,
    collector: Callable[[Any], dict] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    time_fn: Callable[[], float] | None = None,
) -> dict:
    """Fail-closed thermal cooldown gate. Raises VitalsGateError(exit_code=2) on timeout/unreadable sensors."""
    collect = collector or collect_vitals
    sleep = sleep_fn or time.sleep
    now_fn = time_fn or time.monotonic

    t_start = now_fn()
    polls = 0
    while True:
        sample = collect(adb)
        polls += 1
        if log_path is not None:
            append_jsonl(log_path, sample, adb=adb)

        thermals = sample.get("thermals") if isinstance(sample.get("thermals"), dict) else {}
        soc_c = thermals.get("max_soc_c")
        bat_c = thermals.get("battery_c")
        if bat_c is None and isinstance(sample.get("battery"), dict):
            bat_c = sample["battery"].get("temp_c")

        if max_soc_c is not None and soc_c is None:
            raise VitalsGateError("SoC thermal sensor unreadable; failing cooldown gate", exit_code=2)
        if max_battery_c is not None and bat_c is None:
            raise VitalsGateError("battery thermal sensor unreadable; failing cooldown gate", exit_code=2)

        soc_ok = max_soc_c is None or (soc_c is not None and soc_c <= max_soc_c)
        bat_ok = max_battery_c is None or (bat_c is not None and bat_c <= max_battery_c)
        if soc_ok and bat_ok:
            return {
                "ok": True,
                "polls": polls,
                "waited_s": round(max(0.0, now_fn() - t_start), 3),
                "max_soc_c": soc_c,
                "battery_c": bat_c,
                "sample": sample,
            }

        elapsed = now_fn() - t_start
        remaining = timeout_s - elapsed
        if remaining <= 0:
            raise VitalsGateError(
                f"thermal cooldown timed out after {timeout_s}s "
                f"(soc={soc_c}C max={max_soc_c}C, bat={bat_c}C max={max_battery_c}C)",
                exit_code=2,
            )
        sleep(min(max(0.0, poll_interval_s), remaining))


def check_unplugged(sample: dict) -> dict:
    """Fail-closed check requiring USB offline and battery discharging (exit code 4)."""
    bat = _battery_section(sample)
    valid = bool(bat.get("unplugged_valid"))
    usb_online = bat.get("usb_online")
    status = bat.get("status")
    if not valid:
        raise VitalsGateError(
            f"device is not unplugged and discharging (usb_online={usb_online}, status={status!r})",
            exit_code=4,
        )
    return {"ok": True, "usb_online": usb_online, "status": status}


class BrightnessGuard:
    """Context manager saving/restoring Android `screen_brightness` and `screen_brightness_mode`.

    When a session journal context is active (`journal_id`, `lock_dir`, or active lease env vars),
    mutations and teardown route through the single session journal authority with unchanged-value
    and owner-edit protection. Standalone usage applies the same owner-edit check so no competing
    restore authority can blindly overwrite owner changes.
    """

    def __init__(
        self,
        adb: Any,
        target_level: int | None = None,
        *,
        lock_dir: str | Path | None = None,
        owner: str | None = None,
        token: str | None = None,
        generation: int | None = None,
        journal_id: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.adb = adb
        if target_level is not None:
            lvl = int(target_level)
            if lvl < 0 or lvl > 255:
                raise ValueError(f"brightness level must be in 0..255, got {target_level}")
            self.target_level: int | None = lvl
        else:
            self.target_level = None
        self.lock_dir = lock_dir
        self.owner = owner
        self.token = token
        self.generation = generation
        self.journal_id = journal_id
        self.env = env
        self.original_level: str | None = None
        self.original_mode: str | None = None
        self.applied_mode: str | None = None
        self.applied_level: str | None = None
        self._journal_op_ids: list[str] = []
        self._journal_device: str | None = None
        self._used_journal = False
        self._modified = False

    def __enter__(self) -> "BrightnessGuard":
        if self.target_level is None:
            return self

        if self.journal_id or self.lock_dir is not None:
            from .journal import apply_journaled_mutation
            from .lock import device_lock_key

            dev_key = device_lock_key(self.adb)
            self._journal_device = dev_key
            common = {
                "device": dev_key,
                "owner": self.owner,
                "token": self.token,
                "generation": self.generation,
                "journal_id": self.journal_id,
                "lock_dir": self.lock_dir,
                "env": self.env,
            }
            mode_entry = apply_journaled_mutation(self.adb, "brightness_mode", "0", **common)
            self.original_mode = mode_entry.get("original_value")
            self.applied_mode = mode_entry.get("applied_value")
            self._journal_op_ids.append(str(mode_entry["op_id"]))
            try:
                lvl_entry = apply_journaled_mutation(
                    self.adb, "brightness", str(self.target_level), **common
                )
            except BaseException:
                self._used_journal = True
                self._modified = True
                self.__exit__(None, None, None)
                raise
            self.original_level = lvl_entry.get("original_value")
            self.applied_level = lvl_entry.get("applied_value")
            self._journal_op_ids.append(str(lvl_entry["op_id"]))
            self._used_journal = True
            self._modified = True
            return self

        lvl = _safe_shell(self.adb, "settings", "get", "system", "screen_brightness").strip()
        mode = _safe_shell(self.adb, "settings", "get", "system", "screen_brightness_mode").strip()
        self.original_level = lvl if lvl and lvl != "null" else None
        self.original_mode = mode if mode and mode != "null" else None

        self.adb.shell("settings", "put", "system", "screen_brightness_mode", "0")
        self.applied_mode = "0"
        self.adb.shell("settings", "put", "system", "screen_brightness", str(self.target_level))
        self.applied_level = str(self.target_level)
        self._modified = True
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if not self._modified:
            return False
        if self._used_journal and self._journal_device is not None:
            from .journal import restore_mutation_entries

            try:
                restore_mutation_entries(
                    self._journal_device,
                    list(self._journal_op_ids),
                    journal_id=self.journal_id,
                    lock_dir=self.lock_dir,
                    adb=self.adb,
                )
            finally:
                self._modified = False
            return False
        try:
            # Owner-edit protection: restore only if live value still matches what we applied.
            if self.original_mode is not None:
                try:
                    live_mode = _safe_shell(self.adb, "settings", "get", "system", "screen_brightness_mode").strip()
                    if not live_mode or live_mode == self.applied_mode:
                        self.adb.shell("settings", "put", "system", "screen_brightness_mode", self.original_mode)
                except Exception:
                    pass
            if self.original_level is not None:
                try:
                    live_lvl = _safe_shell(self.adb, "settings", "get", "system", "screen_brightness").strip()
                    if not live_lvl or live_lvl == self.applied_level:
                        self.adb.shell("settings", "put", "system", "screen_brightness", self.original_level)
                except Exception:
                    pass
        finally:
            self._modified = False
        return False


def _parse_taskset_mask(mask: str) -> str:
    """Validate and normalize an affinity mask into Android toybox hex without `0x`."""
    if not isinstance(mask, str):
        raise ValueError("taskset mask must be a string")
    raw = mask.strip()
    if not raw or _SHELL_META_RE.search(raw):
        raise ValueError(f"unsafe or empty taskset mask: {mask!r}")

    if _HEX_MASK_RE.match(raw):
        val = int(raw, 16)
        if val <= 0:
            raise ValueError("taskset mask must select at least one CPU")
        return f"{val:x}"

    if _HEX_LETTERS_RE.match(raw):
        val = int(raw, 16)
        if val <= 0:
            raise ValueError("taskset mask must select at least one CPU")
        return f"{val:x}"

    if _CPU_LIST_RE.match(raw):
        bitmask = 0
        for part in raw.split(","):
            if "-" in part:
                lo_s, hi_s = part.split("-", 1)
                lo, hi = int(lo_s), int(hi_s)
                if lo > hi or hi > 127:
                    raise ValueError(f"invalid CPU range in taskset mask: {part!r}")
                for cpu in range(lo, hi + 1):
                    bitmask |= 1 << cpu
            else:
                cpu = int(part)
                if cpu > 127:
                    raise ValueError(f"CPU index out of range in taskset mask: {part!r}")
                bitmask |= 1 << cpu
        if bitmask <= 0:
            raise ValueError("taskset mask must select at least one CPU")
        return f"{bitmask:x}"

    raise ValueError(f"invalid taskset mask {mask!r}; expected '0-6' CPU list or '0x7f' hex mask")


def wrap_taskset(cmd: Sequence[str] | str, mask: str) -> list[str]:
    """Validate affinity mask (`0-6` or `0x7f`) and wrap command in `['taskset', hex_mask, ...]`."""
    hex_mask = _parse_taskset_mask(mask)
    if isinstance(cmd, str):
        if not cmd.strip() or _SHELL_META_RE.search(cmd):
            raise ValueError("command string contains unsafe shell metacharacters or is empty")
        parts = shlex.split(cmd)
    else:
        parts = [str(c) for c in cmd]
    if not parts:
        raise ValueError("command must not be empty")
    for tok in parts:
        if not tok or "\n" in tok or "\r" in tok or "\x00" in tok:
            raise ValueError("command argument contains invalid control characters")
    return ["taskset", hex_mask, *parts]


def append_jsonl(path: str | Path, record: dict, *, adb: Any = None) -> Path:
    """Redact and append one JSON line to `path`."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    clean = redact_obj(record, adb)
    line = json.dumps(clean, separators=(",", ":")) + "\n"
    with dest.open("a", encoding="utf-8") as fh:
        fh.write(line)
    return dest


def _stats(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"min": None, "max": None, "avg": None}
    return {
        "min": round(min(values), 4),
        "max": round(max(values), 4),
        "avg": round(sum(values) / len(values), 4),
    }


def summarize_vitals(samples: Sequence[dict]) -> dict:
    """Summarize a sequence of vitals samples."""
    items = list(samples)
    if not items:
        return {
            "sample_count": 0,
            "duration_s": 0.0,
            "unplugged_all_valid": False,
            "energy": None,
            "power_mw": _stats([]),
            "thermals": {
                "max_soc_c": _stats([]),
                "battery_c": _stats([]),
                "skin_c": _stats([]),
            },
            "gpu_freq_hz": _stats([]),
        }

    energy = compute_energy_delta(items[0], items[-1]) if len(items) >= 2 else compute_energy_delta(items[0], items[0])
    powers = [
        float(p)
        for s in items
        if isinstance((p := _battery_section(s).get("power_mw")), (int, float))
    ]
    if len(items) >= 2 and powers and energy.get("duration_s") is not None:
        energy["estimated_mj"] = round((sum(powers) / len(powers)) * energy["duration_s"], 4)

    soc_vals = [
        float(v) for s in items
        if isinstance(s.get("thermals"), dict)
        and isinstance((v := s["thermals"].get("max_soc_c")), (int, float))
    ]
    bat_vals = [
        float(v) for s in items
        if isinstance(s.get("thermals"), dict)
        and isinstance((v := s["thermals"].get("battery_c")), (int, float))
    ]
    skin_vals = [
        float(v) for s in items
        if isinstance(s.get("thermals"), dict)
        and isinstance((v := s["thermals"].get("skin_c")), (int, float))
    ]
    gpu_vals = [
        float(v) for s in items
        if isinstance(s.get("gpu_freq"), dict)
        and isinstance((v := s["gpu_freq"].get("cur_freq")), (int, float))
    ]

    unplugged_all_valid = all(bool(_battery_section(s).get("unplugged_valid")) for s in items)
    return {
        "sample_count": len(items),
        "duration_s": energy.get("duration_s") or 0.0,
        "unplugged_all_valid": unplugged_all_valid,
        "energy": energy,
        "power_mw": _stats(powers),
        "thermals": {
            "max_soc_c": _stats(soc_vals),
            "battery_c": _stats(bat_vals),
            "skin_c": _stats(skin_vals),
        },
        "gpu_freq_hz": _stats(gpu_vals),
        "latest_frames": items[-1].get("frames"),
    }


def attach_to_run_json(
    run_dir: str | Path,
    *,
    vitals: dict | None = None,
    faults: dict | None = None,
    adb: Any = None,
) -> Path:
    """Atomically attach `vitals` and/or `faults` payloads to `<run_dir>/run.json`."""
    run_path = Path(run_dir) / "run.json"
    if not run_path.is_file():
        raise FileNotFoundError(f"run.json not found in {run_dir}")
    doc = json.loads(run_path.read_text(encoding="utf-8"))
    if vitals is not None:
        doc["vitals"] = redact_obj(vitals, adb)
    if faults is not None:
        doc["faults"] = redact_obj(faults, adb)
    tmp = run_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, run_path)
    return run_path


def check_live_busy_processes(adb: Any, patterns: Sequence[str] = DEFAULT_BUSY_PROCESSES) -> list[str]:
    """Lightweight check for competing heavy workloads on device via `ps`."""
    out = _safe_shell(adb, "ps", "-A", "-o", "NAME")
    if not out:
        out = _safe_shell(adb, "ps", "-A")
    if not out:
        return []
    targets = {p.casefold() for p in patterns}
    found: list[str] = []
    for line in out.splitlines():
        tokens = line.strip().split()
        if not tokens:
            continue
        proc = tokens[-1].rsplit("/", 1)[-1].casefold()
        if proc in targets and proc not in found:
            found.append(proc)
    return found


# ---------------------------------------------------------------------------
# Thermal-guarded closed-stage workflow
# ---------------------------------------------------------------------------

THERMAL_WORKFLOW_SCHEMA = "phonelab.thermal-workflow.v1"
THERMAL_WORKFLOW_RESULT_SCHEMA = "phonelab.thermal-workflow-result.v1"
MAX_WORKFLOW_STAGES = 32

# Sensor name -> thermal zone role. The hottest current HAL reading of that role is the sample.
_WORKFLOW_SENSORS: dict[str, str] = {"max_soc_c": "soc", "battery_c": "battery", "skin_c": "skin"}

_WORKFLOW_LEASE_TTL_S = 60.0
_WORKFLOW_POLL_S = 0.02
# How long an interrupted stage may take to stop before the device counts as still busy.
_STAGE_STOP_LIMIT_S = 6.0
_REMOTE_CLEANUP_LIMIT_S = 3.0
_MAX_SAMPLING_GAPS = 32
# Longer than any stage may run, so telemetry never takes an incident bundle (logcat, screenshot).
_NEVER_STALLS_S = 86400.0
_CPU_LOAD_ARGV = ("sha256sum", "/dev/zero")
_TRANSPORT_PROBE_S = 2.0
# Marks a file that a stage wrote, apart from the artifact names that the caller supplies.
_OUTPUT_PREFIX = "output:"

_WORKFLOW_EXIT_CODES: dict[str, int] = {
    WORKFLOW_COMPLETED: 0,
    WORKFLOW_THERMAL_ABORT: 4,
    WORKFLOW_COOLDOWN_TIMEOUT: 4,
    WORKFLOW_LEASE_LOST: 4,
    WORKFLOW_INTERRUPTED_TRANSPORT: 4,
    WORKFLOW_HOST_STALL: 4,
    WORKFLOW_STAGE_FAILED: 1,
    WORKFLOW_STAGE_TIMEOUT: 1,
}


class _StageError(Exception):
    """A stage ran but did not succeed. The message is safe to report."""


class _StageUnsettledError(_StageError):
    """A stage may have left work running on the device."""


class _TransportWatch:
    """Latches a lost device link, so that it is not mistaken for a hot device or a failed stage."""

    def __init__(self, adb: Any) -> None:
        self._adb = adb
        self.lost = threading.Event()

    def check(self, cancel: threading.Event) -> None:
        """Ask adb for the link state after a failed command. A failed command alone proves nothing."""
        from .exec_cmd import _bounded_run

        if self.lost.is_set() or cancel.is_set():
            return
        code, out = _bounded_run([*self._adb._prefix(), "get-state"], _TRANSPORT_PROBE_S, cancel=cancel)
        if not cancel.is_set() and (code != 0 or out.strip() != "device"):
            self.lost.set()


def _host_clock() -> float:
    """Return monotonic seconds that also count while the host sleeps, which `time.monotonic` does not."""
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


class _StallWatch:
    """Latches a pause of the host loop. While the host was paused, nothing guarded the device."""

    def __init__(self, timeout_s: float) -> None:
        self.timeout_s = timeout_s
        self.max_gap_s = 0.0
        self.detected = False
        self.restart()

    def restart(self) -> None:
        self._last = _host_clock()

    def tick(self) -> bool:
        gap_s = _host_clock() - self._last
        self.restart()
        self.max_gap_s = max(self.max_gap_s, gap_s)
        self.detected = self.detected or gap_s > self.timeout_s
        return self.detected


class _InterruptibleAdb:
    """Shell-only device view for stages and sampling; setting `cancel` kills the running command.

    It has no `exec_out` or `screencap`, so nothing that uses it can capture screen content.
    """

    def __init__(self, adb: Any, cancel: threading.Event, transport: _TransportWatch | None = None) -> None:
        self._adb = adb
        self._cancel = cancel
        self._transport = transport

    def redact(self, text: str) -> str:
        return self._adb.redact(text)

    def shell(self, *args: str, timeout: float = 15) -> str:
        from .exec_cmd import _bounded_run

        if self._cancel.is_set():
            raise AdbError("device command was interrupted")
        code, out = _bounded_run([*self._adb._prefix(), "shell", *args], timeout, cancel=self._cancel)
        if code != 0 and self._transport is not None:
            self._transport.check(self._cancel)
        if code is None:
            raise AdbError("device command was interrupted or timed out")
        if code:
            raise AdbError(f"device command failed (exit {code})")
        return out


@dataclass(frozen=True)
class _StageContext:
    adb: _InterruptibleAdb
    host_adb: Any
    cancel: threading.Event
    duration_s: float
    out_dir: Path | None


def _stage_vitals_sample(ctx: _StageContext) -> dict[str, Any]:
    thermals = collect_vitals(ctx.adb)["thermals"]
    output = {name: thermals[name] for name in _WORKFLOW_SENSORS}
    if all(value is None for value in output.values()):
        raise _StageError("no temperature could be read")
    return output


def _stage_check_gpu(ctx: _StageContext) -> dict[str, Any]:
    from .faults import check_stuck_gpu

    report = check_stuck_gpu(ctx.adb, sleep_fn=ctx.cancel.wait)
    if report["wedged"]:
        raise _StageError("GPU looks wedged: " + "; ".join(report["reasons"]))
    if report["degraded"]:
        raise _StageError("GPU health could not be read")
    return {"wedged": False}


def _stage_telemetry(ctx: _StageContext) -> dict[str, Any]:
    from .telemetry import run_telemetry

    assert ctx.out_dir is not None  # checked before the lease
    summary = run_telemetry(
        ctx.adb,
        out_dir=ctx.out_dir,
        duration_s=ctx.duration_s,
        stall_sec=_NEVER_STALLS_S,
        stall_followup_sec=None,
        no_screenshot=True,
        cancel_event=ctx.cancel,
    )
    return {"records_emitted": summary["records_emitted"]}


def _stage_cpu_load(ctx: _StageContext) -> dict[str, Any]:
    """Run one fixed single-core load, bounded on the device, and prove that it is gone afterwards."""
    from .exec_cmd import (
        _DEVICE_TIMEOUT_CODES,
        ExecOptions,
        _cleanup_remote,
        _HostProcess,
        _split_handshake,
        build_remote_command,
    )

    options = ExecOptions(timeout_s=ctx.duration_s, kill_after_s=1.0, cleanup_timeout_s=_REMOTE_CLEANUP_LIMIT_S)
    marker = f"phonelab-exec-{secrets.token_hex(8)}"
    command = build_remote_command(_CPU_LOAD_ARGV, options, marker)
    host = _HostProcess([*ctx.host_adb._prefix(), "shell", command])
    while host.proc.poll() is None and not ctx.cancel.wait(_WORKFLOW_POLL_S):
        pass
    interrupted = host.proc.poll() is None
    if interrupted:
        host.kill(0.05)
    else:
        host.drain()
    _rest, pids, _mode = _split_handshake(host.stderr.read()[0] + b"\n" + host.stdout.read()[0], marker)
    cleanup = _cleanup_remote(ctx.host_adb, pids, options)
    if cleanup != "cleaned":
        raise _StageUnsettledError(f"the load may still be running on the device (cleanup={cleanup})")
    if interrupted:
        raise _StageError("the load was interrupted")
    if host.proc.returncode not in _DEVICE_TIMEOUT_CODES:
        raise _StageError(f"the load ended early (exit {host.proc.returncode})")
    return {"load_s": round(host.elapsed(), 3)}


@dataclass(frozen=True)
class WorkflowOperation:
    """One registered stage operation. Callers choose an ID; they never supply a command."""

    run: Callable[[_StageContext], dict[str, Any]]
    roles: frozenset[str]
    max_deadline_s: float
    timed: bool = False  # runs for the caller's `duration_s`
    writes_output: bool = False  # needs `out_dir`


_ANY_ROLE = frozenset({"lab", "personal"})
_LAB_ONLY = frozenset({"lab"})

WORKFLOW_OPERATIONS: Mapping[str, WorkflowOperation] = MappingProxyType(
    {
        "vitals.sample": WorkflowOperation(_stage_vitals_sample, _ANY_ROLE, 120.0),
        "faults.check-gpu": WorkflowOperation(_stage_check_gpu, _ANY_ROLE, 120.0),
        "telemetry.run": WorkflowOperation(_stage_telemetry, _ANY_ROLE, 7200.0, timed=True, writes_output=True),
        # Uses the `exec` machinery, so it needs the same exact-serial lab authorization.
        "exec.cpu-load": WorkflowOperation(_stage_cpu_load, _LAB_ONLY, 1800.0, timed=True),
    }
)


def _spec_number(value: Any, name: str, *, allow_zero: bool = False, integer: bool = False) -> None:
    kinds = int if integer else (int, float)
    if isinstance(value, bool) or not isinstance(value, kinds) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite {'integer' if integer else 'number'}")
    if value < 0 or (value == 0 and not allow_zero):
        raise ValueError(f"{name} must be {'zero or ' if allow_zero else ''}positive")


def _spec_fields(raw: Any, what: str, required: set[str], optional: frozenset[str] = frozenset()) -> None:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{what} must be an object")
    if required - set(raw):
        raise ValueError(f"{what} is missing {sorted(required - set(raw))}")
    if set(raw) - required - optional:
        raise ValueError(
            f"{what} has unsupported fields; stages are a flat list with no commands, conditions, or loops"
        )


@dataclass(frozen=True)
class WorkflowStage:
    """A registered operation ID and its limits. Error messages never repeat the rejected input."""

    op: str
    deadline_s: float
    duration_s: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.op, str) or self.op not in WORKFLOW_OPERATIONS:
            raise ValueError(f"unknown stage operation; expected one of {sorted(WORKFLOW_OPERATIONS)}")
        operation = WORKFLOW_OPERATIONS[self.op]
        _spec_number(self.deadline_s, "stage deadline_s")
        if self.deadline_s > operation.max_deadline_s:
            raise ValueError(f"{self.op} deadline_s must be at most {operation.max_deadline_s:g}")
        if not operation.timed:
            if self.duration_s is not None:
                raise ValueError(f"{self.op} does not take duration_s")
            return
        _spec_number(self.duration_s, f"{self.op} duration_s")
        if self.duration_s >= self.deadline_s:  # type: ignore[operator]
            raise ValueError(f"{self.op} duration_s must be below deadline_s")

    @classmethod
    def from_spec(cls, raw: Mapping[str, Any]) -> WorkflowStage:
        _spec_fields(raw, "stage", {"op", "deadline_s"}, frozenset({"duration_s"}))
        return cls(raw["op"], raw["deadline_s"], raw.get("duration_s"))


@dataclass(frozen=True)
class ThermalWorkflowSpec:
    """Caller-supplied limits and a flat stage list. Nothing has a default: every limit is explicit.

    Stages start only while `temp < start_below_c` and are aborted once `temp >= abort_at_or_above_c`.
    """

    sensor: str
    start_below_c: float
    abort_at_or_above_c: float
    sample_interval_ms: int
    max_sample_age_ms: int
    cooldown_timeout_s: float
    pre_checks: tuple[StateCheck, ...]
    post_checks: tuple[StateCheck, ...]
    stages: tuple[WorkflowStage, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.sensor, str) or self.sensor not in _WORKFLOW_SENSORS:
            raise ValueError(f"sensor must be one of {sorted(_WORKFLOW_SENSORS)}")
        _spec_number(self.start_below_c, "start_below_c")
        _spec_number(self.abort_at_or_above_c, "abort_at_or_above_c")
        if self.start_below_c >= self.abort_at_or_above_c:
            raise ValueError("start_below_c must be below abort_at_or_above_c")
        _spec_number(self.sample_interval_ms, "sample_interval_ms", integer=True)
        _spec_number(self.max_sample_age_ms, "max_sample_age_ms", integer=True)
        if self.max_sample_age_ms <= self.sample_interval_ms:
            raise ValueError("max_sample_age_ms must be above sample_interval_ms, or every sample goes stale")
        _spec_number(self.cooldown_timeout_s, "cooldown_timeout_s", allow_zero=True)
        for name, kind, limit in (
            ("pre_checks", StateCheck, MAX_STATE_CHECKS),
            ("post_checks", StateCheck, MAX_STATE_CHECKS),
            ("stages", WorkflowStage, MAX_WORKFLOW_STAGES),
        ):
            items = getattr(self, name)
            if not isinstance(items, tuple) or not all(isinstance(item, kind) for item in items):
                raise ValueError(f"{name} must be a tuple of {kind.__name__}")
            if len(items) > limit:
                raise ValueError(f"at most {limit} {name} are allowed")
        if not self.stages:
            raise ValueError("stages must not be empty")
        for name in ("pre_checks", "post_checks"):
            targets = [(check.category, check.target) for check in getattr(self, name)]
            if len(set(targets)) != len(targets):
                raise ValueError(f"{name} must not repeat a check")

    @classmethod
    def from_spec(cls, raw: Mapping[str, Any]) -> ThermalWorkflowSpec:
        """Parse one `phonelab.thermal-workflow.v1` object. Every field is required."""
        names = set(cls.__dataclass_fields__)
        _spec_fields(raw, "workflow spec", names | {"schema"})
        if raw["schema"] != THERMAL_WORKFLOW_SCHEMA:
            raise ValueError(f"workflow schema must be {THERMAL_WORKFLOW_SCHEMA}")
        for name in ("pre_checks", "post_checks", "stages"):
            if not isinstance(raw[name], (list, tuple)):
                raise ValueError(f"{name} must be a list")
        values = {name: raw[name] for name in names}
        for name in ("pre_checks", "post_checks"):
            values[name] = tuple(StateCheck.from_spec(c, check_id=f"sc-{i}") for i, c in enumerate(raw[name], 1))
        values["stages"] = tuple(WorkflowStage.from_spec(stage) for stage in raw["stages"])
        return cls(**values)

    def limits(self) -> dict[str, Any]:
        return {
            name: getattr(self, name)
            for name in self.__dataclass_fields__
            if name not in ("pre_checks", "post_checks", "stages")
        }


def workflow_protocol_digest(spec: ThermalWorkflowSpec, *, device: str, hardware_id: str = "") -> str:
    """Return the SHA-256 of every limit, check, and stage, and of the device that they apply to."""
    protocol = {"schema": THERMAL_WORKFLOW_SCHEMA, "spec": asdict(spec), "device": device, "hardware_id": hardware_id}
    return hashlib.sha256(_canonical_json(protocol).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ThermalBreach:
    """Why the guard tripped, and the monotonic time from which abort latency is counted."""

    reason: str  # "threshold", "stale_sample", or "missing_sample"
    since: float
    temp_c: float | None
    sample_age_ms: float


class ThermalGuard:
    """Start gate and latched mid-run abort over a stream of samples.

    A sample's age counts from when its read began, so a slow read never looks fresher than it is.
    """

    def __init__(self, spec: ThermalWorkflowSpec, *, time_fn: Callable[[], float] = time.monotonic) -> None:
        self._spec = spec
        self._now = time_fn
        self._lock = threading.Lock()
        self._origin = self._last_at = time_fn()
        self._armed = False
        self._breach: ThermalBreach | None = None
        self.last_temp_c: float | None = None
        self.start_temp_c: float | None = None
        self.max_temp_c: float | None = None
        self._samples = 0
        self._max_gap_s = 0.0
        self._gap_count = 0
        self._gaps: list[dict[str, float]] = []

    def record(self, temp_c: float | None, *, started_at: float) -> None:
        """Add one read. `None` means the sensor gave no value, which trips the guard."""
        with self._lock:
            if self._breach is not None:
                return
            if temp_c is None:
                self._trip("missing_sample", started_at)
                return
            self._check_age()  # A late sample does not erase the gap before it.
            if self._breach is not None:
                return
            self._note_gap(started_at)
            self._samples += 1
            self._last_at = started_at
            self.last_temp_c = temp_c
            self.max_temp_c = temp_c if self.max_temp_c is None else max(self.max_temp_c, temp_c)
            if self._armed and temp_c >= self._spec.abort_at_or_above_c:
                self._trip("threshold", started_at)

    def breach(self) -> ThermalBreach | None:
        with self._lock:
            self._check_age()
            return self._breach

    def try_start(self) -> bool:
        """Arm the mid-run abort when the latest fresh sample is strictly below the start limit."""
        with self._lock:
            self._check_age()
            if self._breach is not None or self.last_temp_c is None:
                return False
            if self.last_temp_c < self._spec.start_below_c:
                self._armed = True
                self.start_temp_c = self.last_temp_c
            return self._armed

    def _check_age(self) -> None:
        limit_s = self._spec.max_sample_age_ms / 1000.0
        if self._breach is None and self._now() - self._last_at > limit_s:
            self._trip("stale_sample", self._last_at + limit_s)

    def _trip(self, reason: str, since: float) -> None:
        now = self._now()
        if reason != "threshold":
            self._note_gap(now, always=True)
        self._breach = ThermalBreach(reason, since, self.last_temp_c, round((now - self._last_at) * 1000.0, 3))

    def _note_gap(self, until: float, *, always: bool = False) -> None:
        """Record a stretch in which at least one scheduled sample was missed."""
        gap_s = until - self._last_at
        self._max_gap_s = max(self._max_gap_s, gap_s)
        if not always and gap_s < 2 * self._spec.sample_interval_ms / 1000.0:
            return
        self._gap_count += 1
        if len(self._gaps) == _MAX_SAMPLING_GAPS:
            self._gaps.pop(0)
        self._gaps.append(
            {
                "start_ms": round((self._last_at - self._origin) * 1000.0, 3),
                "duration_ms": round(gap_s * 1000.0, 3),
            }
        )

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "start_temp_c": self.start_temp_c,
                "last_temp_c": self.last_temp_c,
                "max_temp_c": self.max_temp_c,
                "sample_count": self._samples,
                "max_gap_ms": round(self._max_gap_s * 1000.0, 3),
                "gap_count": self._gap_count,
                "gaps": list(self._gaps),
            }


def read_workflow_sensor(adb: Any, sensor: str, *, timeout: float) -> float | None:
    """Return the hottest current HAL reading for `sensor`, or None. Cached readings have no known age."""
    try:
        text = adb.shell("dumpsys", "thermalservice", timeout=timeout)
    except Exception:
        return None
    temps = [
        zone["temp_c"]
        for zone in parse_thermalservice(text)["zones"]
        if zone["source"] == "hal" and zone["role"] == _WORKFLOW_SENSORS[sensor]
    ]
    return max(temps) if temps else None


class _StoppableThread(threading.Thread):
    def __init__(self, target: Callable[[threading.Event], None], name: str) -> None:
        super().__init__(daemon=True, name=name)
        self._body = target
        self._stop_event = threading.Event()

    def run(self) -> None:
        self._body(self._stop_event)

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(3.0)


@dataclass
class _WorkflowRun:
    """Mutable state of one run, kept outside the control flow so cleanup can always see it."""

    guard: ThermalGuard
    lease_lost: threading.Event
    settled: bool = True
    verdict: str = WORKFLOW_COMPLETED
    abort: dict[str, Any] | None = None
    stages: list[dict[str, Any]] = field(default_factory=list)
    cooldown_waited_ms: float = 0.0
    transport: _TransportWatch | None = None  # only when the caller checkpoints or reconnects
    stall: _StallWatch | None = None  # only with `host_stall_timeout_s`
    handoff: OwnerHandoff | None = None
    interruptions: list[dict[str, Any]] = field(default_factory=list)
    completed: list[int] = field(default_factory=list)
    revalidated: bool = False

    def halt_verdict(self) -> str | None:
        """Return why the run must stop now, or None. Each call from the host loop is one stall-watch tick."""
        stalled = self.stall is not None and self.stall.tick()
        if self.lease_lost.is_set():
            return WORKFLOW_LEASE_LOST
        if stalled:
            return WORKFLOW_HOST_STALL
        if self.transport is not None and self.transport.lost.is_set():
            return WORKFLOW_INTERRUPTED_TRANSPORT
        return WORKFLOW_THERMAL_ABORT if self.guard.breach() is not None else None

    def halt(self, verdict: str) -> None:
        self.verdict = verdict
        breach = self.guard.breach()
        if verdict == WORKFLOW_THERMAL_ABORT and breach is not None:
            self.abort = {
                "reason": breach.reason,
                "temp_c": breach.temp_c,
                "sample_age_ms": breach.sample_age_ms,
                "latency_ms": round((time.monotonic() - breach.since) * 1000.0, 3),
            }


def _wait_for_start(run: _WorkflowRun, timeout_s: float) -> bool:
    started = time.monotonic()
    if run.stall is not None:
        run.stall.restart()  # preflight and the caller's hooks may take their time
    try:
        while not run.guard.try_start():
            if verdict := run.halt_verdict():
                run.halt(verdict)
                return False
            # The first sample always gets its chance, even with a zero timeout.
            if run.guard.last_temp_c is not None and time.monotonic() - started >= timeout_s:
                run.halt(WORKFLOW_COOLDOWN_TIMEOUT)
                return False
            time.sleep(_WORKFLOW_POLL_S)
        return True
    finally:
        run.cooldown_waited_ms = round(run.cooldown_waited_ms + (time.monotonic() - started) * 1000.0, 3)


def _run_workflow_stage(run: _WorkflowRun, adb: Any, stage: WorkflowStage, out_dir: Path | None) -> dict[str, Any]:
    """Run one stage in a worker thread; interrupt it on a breach, a lost lease, or its deadline."""
    cancel = threading.Event()
    stage_adb = _InterruptibleAdb(adb, cancel, run.transport)
    context = _StageContext(stage_adb, adb, cancel, float(stage.duration_s or 0.0), out_dir)
    outcome: dict[str, Any] = {}
    done = threading.Event()

    def _work() -> None:
        try:
            outcome["output"] = WORKFLOW_OPERATIONS[stage.op].run(context)
        except _StageUnsettledError as exc:
            outcome.update(error=str(exc), unsettled=True)
        except OwnerHandoff as exc:
            outcome.update(error=str(exc), handoff=exc)
            if exc.code == WAIT_USB_REPLUG and run.transport is not None:
                run.transport.lost.set()
        except Exception as exc:
            outcome["error"] = str(exc) or type(exc).__name__
        finally:
            done.set()

    worker = threading.Thread(target=_work, daemon=True, name="phonelab-workflow-stage")
    started = time.monotonic()
    interrupted_by: str | None = None
    run.settled = False
    try:
        worker.start()  # inside the try: a signal can arrive before start() returns
        while interrupted_by is None and not done.wait(_WORKFLOW_POLL_S):
            interrupted_by = run.halt_verdict()
            if interrupted_by is None and time.monotonic() - started >= stage.deadline_s:
                interrupted_by = WORKFLOW_STAGE_TIMEOUT
    finally:
        cancel.set()
        run.settled = done.wait(_STAGE_STOP_LIMIT_S) and not outcome.get("unsettled")
        if interrupted_by is not None and run.stall is not None:
            run.stall.restart()  # waiting for the stage to stop is not a stall

    record: dict[str, Any] = {"elapsed_ms": round((time.monotonic() - started) * 1000.0, 3)}
    # A breach or lost lease outranks how the stage itself ended.
    verdict = run.halt_verdict() or interrupted_by
    if verdict is None and "output" not in outcome:
        if run.transport is not None:
            run.transport.check(threading.Event())
        verdict = run.halt_verdict() or WORKFLOW_STAGE_FAILED
    run.handoff = outcome.get("handoff")
    if interrupted_by is not None:
        record["status"] = "timed_out" if interrupted_by == WORKFLOW_STAGE_TIMEOUT else "aborted"
    elif "output" in outcome:
        record.update(status="completed", output=outcome["output"])
    else:
        record["status"] = "failed"
    if not run.settled:
        record["error"] = outcome.get("error") or "the stage did not stop in time"
    elif record["status"] == "failed":
        record["error"] = outcome["error"]
    if verdict is not None:
        run.halt(verdict)
    return record


def _authorize_workflow(adb: Any, key: str, spec: ThermalWorkflowSpec, pool_config: Any) -> str:
    """Return the device role, or refuse before the lease and before anything reaches the device."""
    from .devices import assert_lab_device
    from .lock import LockError

    role = resolve_device_role(device_key=key, serial=getattr(adb, "serial", None), pool_config=pool_config)
    restricted = sorted({stage.op for stage in spec.stages if WORKFLOW_OPERATIONS[stage.op].roles == _LAB_ONLY})
    if restricted:
        try:
            assert_lab_device(getattr(adb, "serial", None), pool_config)
        except AdbError as exc:
            raise LockError(
                f"stage operation(s) {', '.join(restricted)} are lab-only: {exc}",
                reason="role_forbidden",
                retryable=False,
                next_action="remove the lab-only stages, or use a device the owner listed as role 'lab'",
                exit_code=3,
            ) from None
    return role


def _stage_id(index: int) -> str:
    return f"stage-{index:02d}"


def _stage_output_dir(out_dir: Path, index: int) -> Path:
    """Return an unused directory for one attempt, so an earlier attempt's timeline is never appended to."""
    path = out_dir / _stage_id(index)
    attempt = 1
    while path.exists():
        attempt += 1
        path = out_dir / f"{_stage_id(index)}-attempt-{attempt}"
    return path


def _hash_outputs(out_dir: Path, stage_dir: Path | None) -> dict[str, str]:
    if stage_dir is None or not stage_dir.is_dir():
        return {}
    files = [path for path in sorted(stage_dir.rglob("*")) if path.is_file() and not path.is_symlink()]
    return {f"{_OUTPUT_PREFIX}{path.relative_to(out_dir).as_posix()}": sha256_file(path) for path in files}


def _load_resume_point(
    path: str | Path,
    spec: ThermalWorkflowSpec,
    *,
    protocol_digest: str,
    artifacts: Mapping[str, str],
    block_position: Any,
    out_dir: str | Path | None,
) -> list[StageCheckpoint]:
    """Return the checkpoints of this exact run, or `[]` for a new one. Raises when any of them is unusable."""
    checkpoints = load_stage_checkpoints(path)
    for index, checkpoint in enumerate(checkpoints, 1):
        recorded = checkpoint.artifact_sha256
        outputs = {
            name: digest
            for name, digest in (recorded.items() if isinstance(recorded, Mapping) else ())
            if name.startswith(_OUTPUT_PREFIX)
        }
        paths = {name: Path(name.removeprefix(_OUTPUT_PREFIX)) for name in outputs}
        if any(relative.is_absolute() or ".." in relative.parts for relative in paths.values()):
            raise _checkpoint_refusal("checkpoint_corrupt", "a stage checkpoint names an output outside out_dir")
        completed = validate_checkpoint_for_resume(
            checkpoint,
            protocol_digest=protocol_digest,
            stage_id=_stage_id(index),
            stage_index=index,
            artifact_sha256={**artifacts, **outputs},
            block_position=block_position,
            artifact_paths={name: Path(out_dir or "") / relative for name, relative in paths.items()},
        )
        # Stages run in order, so only the last one can be unfinished.
        if index > len(spec.stages) or (not completed and index < len(checkpoints)):
            raise _checkpoint_refusal("checkpoint_corrupt", "stage checkpoints do not follow the stage order")
    return checkpoints


def run_thermal_workflow(
    adb: Any,
    spec: ThermalWorkflowSpec,
    *,
    owner: str,
    lock_dir: str | Path | None = None,
    pool_config: Any = None,
    out_dir: str | Path | None = None,
    checkpoint_path: str | Path | None = None,
    artifact_digests: Mapping[str, str] | None = None,
    block_position: Mapping[str, Any] | None = None,
    reconnect_fn: Callable[[], bool] | None = None,
    revalidate_fn: Callable[[], bool] | None = None,
    max_reconnect_attempts: int = 0,
    host_stall_timeout_s: float | None = None,
) -> dict[str, Any]:
    """Run the stages under one lease held from preflight until the post-checks have been proven.

    The run takes its own lease and refuses a device that is already leased. A refused preflight raises
    `LockError` or `OwnerHandoff` after giving the lease back. Every later outcome returns a result with a
    `verdict`; when cleanup cannot be proven, the exit code is 20, and the journal and lease are kept.

    With `checkpoint_path`, each completed stage is saved, and a later call with the same path skips it. The
    call is refused with `LockError` (exit 3) if the spec, device, `artifact_digests`, `block_position`, or a
    stage's output files changed. `revalidate_fn` must return True before any stage is skipped.

    When the device link drops, the stage stops. Up to `max_reconnect_attempts` calls of `reconnect_fn` may
    restore the link; then the pre-checks and `revalidate_fn` must pass and the start gate must open again
    before the stage is repeated. Otherwise the verdict is `interrupted_transport`. A hook passes only by
    returning True.

    `host_stall_timeout_s` stops the run with `host_stall` when the host loop, including checkpoint writes but
    not the hooks, pauses for longer than that. Set it well above the normal scheduling delay.
    """
    from .exec_cmd import _signals_as_interrupt
    from .lock import LockError, acquire_lock, device_lock_key, release_lock, renew_lock

    if not isinstance(spec, ThermalWorkflowSpec):
        raise TypeError("spec must be a ThermalWorkflowSpec; parse mappings with ThermalWorkflowSpec.from_spec")
    if not isinstance(owner, str) or not owner.strip():
        raise LockError("workflow owner must be non-empty", reason="invalid_owner", retryable=False, exit_code=2)
    if out_dir is None and any(WORKFLOW_OPERATIONS[stage.op].writes_output for stage in spec.stages):
        raise ValueError("out_dir is required when a stage writes a timeline")
    for name, hook in (("reconnect_fn", reconnect_fn), ("revalidate_fn", revalidate_fn)):
        if hook is not None and not callable(hook):
            raise ValueError(f"{name} must be callable")
    _spec_number(max_reconnect_attempts, "max_reconnect_attempts", allow_zero=True, integer=True)
    if max_reconnect_attempts and reconnect_fn is None:
        raise ValueError("max_reconnect_attempts needs reconnect_fn")
    if host_stall_timeout_s is not None:
        _spec_number(host_stall_timeout_s, "host_stall_timeout_s")
    if artifact_digests is not None and not isinstance(artifact_digests, Mapping):
        raise ValueError("artifact_digests must map names to SHA-256 digests")
    artifacts = dict(_checked_artifacts(artifact_digests) or {})
    if any(name.startswith(_OUTPUT_PREFIX) for name in artifacts):
        raise ValueError(f"artifact names must not start with {_OUTPUT_PREFIX!r}")
    if block_position is not None and not isinstance(block_position, Mapping):
        raise ValueError("block_position must be an object")
    position = _checked_block_position(block_position)
    key = device_lock_key(adb)
    role = _authorize_workflow(adb, key, spec, pool_config)
    protocol_digest = workflow_protocol_digest(spec, device=key, hardware_id=hashed_hardware_id(adb))

    def _resume_point() -> list[StageCheckpoint]:
        if checkpoint_path is None:
            return []
        return _load_resume_point(
            checkpoint_path,
            spec,
            protocol_digest=protocol_digest,
            artifacts=artifacts,
            block_position=position,
            out_dir=out_dir,
        )

    _resume_point()  # refuse an unusable checkpoint before the lease and before anything reaches the device

    # A unique owner means an existing lease is always refused, never silently joined and then released.
    lease_owner = f"{owner.strip()}:thermal-{secrets.token_hex(4)}"
    lease_stage_lock = threading.Lock()
    active_stage: list[str | None] = ["cooldown"]
    active_eta_s: list[float | None] = [float(spec.cooldown_timeout_s)]
    lease = acquire_lock(
        key,
        owner=lease_owner,
        ttl_s=_WORKFLOW_LEASE_TTL_S,
        lock_dir=lock_dir,
        command="thermal-workflow",
        workload=None,
        stage="cooldown",
        eta_s=float(spec.cooldown_timeout_s),
        session=True,
        adb=adb,
        pool_config=pool_config,
        journal_role=role,
        require_credentials=True,
    )
    credentials = {
        "owner": lease_owner,
        "token": lease["lease_token"],
        "generation": lease["generation"],
        "lock_dir": lock_dir,
    }
    journal_id = lease["session_journal_id"]
    lease_lost = threading.Event()

    def _heartbeat(stop: threading.Event) -> None:
        while not stop.wait(_WORKFLOW_LEASE_TTL_S / 3.0):
            with lease_stage_lock:
                cur_stage = active_stage[0]
                cur_eta_s = active_eta_s[0]
            try:
                renew_lock(
                    key,
                    ttl_s=_WORKFLOW_LEASE_TTL_S,
                    stage=cur_stage,
                    eta_s=cur_eta_s,
                    **credentials,
                )
            except LockError:
                lease_lost.set()
                return
            except OSError:
                continue  # transient host I/O; the next tick retries well inside the TTL

    def _sample(stop: threading.Event) -> None:
        guard = run.guard  # a reconnect starts a new guard and a new sampler
        sensor_adb = _InterruptibleAdb(adb, stop, run.transport)
        while not stop.is_set():
            started = time.monotonic()
            temp_c = read_workflow_sensor(sensor_adb, spec.sensor, timeout=spec.max_sample_age_ms / 1000.0)
            if stop.is_set():
                return
            guard.record(temp_c, started_at=started)
            if guard.breach() is not None:
                return
            stop.wait(max(0.0, started + spec.sample_interval_ms / 1000.0 - time.monotonic()))

    def _release() -> dict[str, Any]:
        """Prove the post-checks and only then drop the lease. A stage still running blocks both."""
        return release_lock(
            key, adb=adb, is_safe_inactive=None if run.settled else lambda: False, **credentials
        )

    def _update_lease_stage(stage: str, eta_s: float) -> None:
        with lease_stage_lock:
            active_stage[0] = stage
            active_eta_s[0] = eta_s

    def _start_sampling() -> None:
        """Start a fresh guard and sampler, and wait for the start gate."""
        nonlocal sampler
        _update_lease_stage("cooldown", float(spec.cooldown_timeout_s))
        run.guard = ThermalGuard(spec)
        sampler = _StoppableThread(_sample, "phonelab-workflow-sensor")
        sampler.start()
        _wait_for_start(run, float(spec.cooldown_timeout_s))

    def _passes(hook: Callable[[], Any]) -> bool:
        try:
            return hook() is True
        except OwnerHandoff as exc:
            run.handoff = exc
            return False
        except Exception:
            return False

    def _revalidate() -> bool:
        if revalidate_fn is not None:
            run.revalidated = _passes(revalidate_fn)
        return revalidate_fn is None or run.revalidated

    def _pre_checks_hold() -> bool:
        require_state_preconditions(key, spec.pre_checks, adb=adb)
        return True

    def _reconnect() -> bool:
        """Restore a lost link within the attempt limit. Returns True when stages may run again."""
        # An unsettled stage may still be running on the device, so nothing may start next to it.
        while (
            run.verdict == WORKFLOW_INTERRUPTED_TRANSPORT
            and run.settled
            and not lease_lost.is_set()
            and len(run.interruptions) < max_reconnect_attempts
        ):
            sampler.stop()
            run.handoff = None
            attempt = {
                "attempt": len(run.interruptions) + 1,
                "outcome": "not_reconnected",
                "sampling": run.guard.summary(),
            }
            run.interruptions.append(attempt)
            if not _passes(reconnect_fn):  # type: ignore[arg-type]
                if run.handoff is not None:
                    break
                continue
            attempt["outcome"] = "not_revalidated"
            if not (_passes(_pre_checks_hold) and _revalidate()):
                break
            attempt["outcome"] = "reconnected"
            run.transport.lost.clear()  # type: ignore[union-attr]
            run.verdict = WORKFLOW_COMPLETED
            _start_sampling()
        return run.verdict == WORKFLOW_COMPLETED

    def _save_checkpoint(checkpoint: StageCheckpoint) -> bool:
        """Save to the journal first: that proves the lease, and only its holder may write the file."""
        try:
            attach_stage_checkpoint(key, checkpoint, journal_id=journal_id, **credentials)
        except LockError:
            lease_lost.set()
            run.halt(WORKFLOW_LEASE_LOST)
            return False
        write_stage_checkpoint(checkpoint_path, checkpoint)  # type: ignore[arg-type]
        return True

    def _finish_stage(index: int, stage_dir: Path | None) -> None:
        """Note how a stage ended. It counts as completed only if nothing halted the run meanwhile."""
        completed = run.verdict == WORKFLOW_COMPLETED
        if checkpoint_path is not None and not lease_lost.is_set():
            reason = f"owner_handoff:{run.handoff.code}" if run.handoff is not None else run.verdict
            failed = run.handoff is None and run.verdict in (WORKFLOW_STAGE_FAILED, WORKFLOW_STAGE_TIMEOUT)
            now = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
            outputs = _hash_outputs(Path(out_dir), stage_dir) if completed and out_dir is not None else {}
            completed &= _save_checkpoint(
                StageCheckpoint(
                    run_id=run_id,
                    stage_id=_stage_id(index),
                    stage_index=index,
                    status=CHECKPOINT_COMPLETED
                    if completed
                    else (CHECKPOINT_FAILED if failed else CHECKPOINT_INTERRUPTED),
                    protocol_digest=protocol_digest,
                    artifact_sha256={**artifacts, **outputs},
                    block_position=position,
                    completed_at_utc=now if completed else None,
                    interruption_reason=None if completed else reason,
                    revalidated=run.revalidated,
                )
            )
        if completed:
            run.completed.append(index)

    heartbeat = _StoppableThread(_heartbeat, "phonelab-workflow-lease")
    sampler = _StoppableThread(_sample, "phonelab-workflow-sensor")
    # The guard is replaced after preflight, so that slow state checks do not age the first sample.
    run = _WorkflowRun(ThermalGuard(spec), lease_lost)
    if checkpoint_path is not None or max_reconnect_attempts or revalidate_fn is not None:
        run.transport = _TransportWatch(adb)
    if host_stall_timeout_s is not None:
        run.stall = _StallWatch(float(host_stall_timeout_s))
    run_id = f"tw-{secrets.token_hex(6)}"
    reused: dict[int, StageCheckpoint] = {}
    heartbeat.start()
    try:
        with _signals_as_interrupt():
            try:
                pre_checks = require_state_preconditions(key, spec.pre_checks, adb=adb)
                if spec.post_checks:
                    record_state_checks(
                        key,
                        [
                            {"category": c.category, "target": c.target, "required": c.required}
                            for c in spec.post_checks
                        ],
                        adb=adb,
                        journal_id=journal_id,
                        **credentials,
                    )
                # Read again now that the lease keeps every other run of this device out.
                saved = _resume_point()
                if saved:
                    run_id = saved[0].run_id
                done_before = {c.stage_index: c for c in saved if c.status == CHECKPOINT_COMPLETED}
                run.completed.extend(done_before)
                if done_before and not _revalidate():
                    run.halt(WORKFLOW_INTERRUPTED_TRANSPORT)
                else:
                    reused = done_before
                    for index, checkpoint in reused.items():
                        if run.verdict == WORKFLOW_COMPLETED:
                            revalidated = checkpoint.revalidated or run.revalidated
                            _save_checkpoint(replace(checkpoint, revalidated=revalidated))
                    if len(reused) < len(spec.stages) and run.verdict == WORKFLOW_COMPLETED:
                        _start_sampling()
                        _reconnect()
                for index, stage in enumerate(spec.stages, 1):
                    base = {"index": index, "op": stage.op}
                    if index in reused:
                        finished_at = reused[index].completed_at_utc
                        run.stages.append({**base, "status": "checkpointed", "completed_at_utc": finished_at})
                        continue
                    record: dict[str, Any] | None = None
                    stage_dir: Path | None = None
                    while run.verdict == WORKFLOW_COMPLETED:
                        if halted := run.halt_verdict():
                            run.halt(halted)
                        else:
                            remaining_s = sum(
                                float(s.deadline_s)
                                for j, s in enumerate(spec.stages, 1)
                                if j >= index and j not in reused
                            )
                            _update_lease_stage(f"{_stage_id(index)}:{stage.op}", remaining_s)
                            if out_dir is not None:
                                stage_dir = Path(out_dir) / _stage_id(index)
                                if run.transport is not None:
                                    stage_dir = _stage_output_dir(Path(out_dir), index)
                            record = _run_workflow_stage(run, adb, stage, stage_dir)
                        if run.verdict == WORKFLOW_COMPLETED or not _reconnect():
                            break
                    if record is None:
                        run.stages.append({**base, "status": "skipped"})
                        continue
                    run.stages.append({**base, **record})
                    _finish_stage(index, stage_dir)
                sampler.stop()
                if not lease_lost.is_set():
                    record_workflow_verdict(key, run.verdict, journal_id=journal_id, **credentials)
            except BaseException:
                sampler.stop()
                # The original error matters more; an unproven cleanup stays visible in the journal.
                with contextlib.suppress(LockError, OwnerHandoff):
                    _release()
                raise

            teardown = "restored"
            handoff: dict[str, Any] | None = None
            teardown_error: str | None = None
            post_checks: list[dict[str, Any]] = []
            released = False
            if lease_lost.is_set():
                # Without the lease this run may not touch the device; `lock reconcile` finishes the journal.
                teardown = "quarantined"
            else:
                try:
                    done = _release()
                    released = bool(done["released"])
                    for item in done.get("journal_summaries", []):
                        post_checks += item.get("state_checks", [])
                except OwnerHandoff as exc:
                    teardown = "wait_restore"
                    handoff = exc.to_payload(command="thermal-workflow")
                    post_checks = list(exc.details.get("blocked_checks") or [])
                except LockError as exc:
                    teardown, teardown_error = "failed", str(exc)
    finally:
        heartbeat.stop()

    exit_code = _WORKFLOW_EXIT_CODES[run.verdict]
    if handoff is None and run.handoff is not None:
        handoff = run.handoff.to_payload(command="thermal-workflow")
    if handoff is not None:
        exit_code = OWNER_HANDOFF_EXIT_CODE
    elif teardown == "failed" and exit_code == 0:
        exit_code = 4
    from .provenance import collect_runtime_provenance

    return redact_obj(
        {
            "schema": THERMAL_WORKFLOW_RESULT_SCHEMA,
            "ok": exit_code == 0,
            "exit_code": exit_code,
            "verdict": run.verdict,
            "status": run.verdict,
            "run_id": run_id,
            "device": key,
            "role": role,
            "limits": spec.limits(),
            "sampling": run.guard.summary(),
            "abort": run.abort,
            "cooldown_waited_ms": run.cooldown_waited_ms,
            "stages": run.stages,
            "resumed_from_checkpoint": bool(reused),
            "skipped_stages": sorted(reused),
            "completed_stages": sorted(run.completed),
            "interruptions": run.interruptions,
            "host_stall_detected": run.stall is not None and run.stall.detected,
            "host_stall": None
            if run.stall is None
            else {"timeout_s": run.stall.timeout_s, "max_gap_ms": round(run.stall.max_gap_s * 1000.0, 3)},
            "pre_checks": pre_checks,
            "post_checks": post_checks,
            "teardown": teardown,
            "teardown_error": teardown_error,
            "lease_released": released,
            "handoff": handoff,
            "runtime_provenance": collect_runtime_provenance(redact_paths=False),
        },
        adb,
    )


def _format_vitals_human(sample: dict) -> str:
    bat = sample.get("battery") or {}
    th = sample.get("thermals") or {}
    gpu = sample.get("gpu_freq") or {}
    sf = (sample.get("frames") or {}).get("surfaceflinger") or {}
    parts = [
        f"bat={bat.get('status') or '?'} {bat.get('level_pct')}%",
        f"power={bat.get('power_mw')}mW",
        f"usb={bat.get('usb_online')}",
        f"soc={th.get('max_soc_c')}C",
        f"bat_t={th.get('battery_c')}C",
        f"skin={th.get('skin_c')}C",
    ]
    if gpu:
        parts.append(f"gpu={gpu.get('cur_mhz')}MHz")
    if sf.get("fps_avg") is not None:
        parts.append(f"fps={sf.get('fps_avg')} missed={sf.get('missed_frames')}")
    return " | ".join(parts)


def _add_optional_flag(parser: argparse.ArgumentParser, *opts: str, **kwargs: Any) -> None:
    if any(opt in parser._option_string_actions for opt in opts):
        return
    parser.add_argument(*opts, **kwargs)


def register_vitals_cli(sub: argparse._SubParsersAction, device_parent: argparse.ArgumentParser) -> None:
    vit = sub.add_parser("vitals", help="collect unrooted thermal, power, and frame vitals", parents=[device_parent])
    vit.add_argument("--package", help="target Android package for gfxinfo framestats")
    vit.add_argument("--surface-layer", help="SurfaceFlinger layer name for --latency")
    vit.add_argument("--watch", type=float, metavar="SEC", help="continuously sample every SEC seconds")
    vit.add_argument("--wait-cool", type=float, metavar="TEMPC", help="wait until max_soc_c <= TEMPC")
    vit.add_argument("--max-bat", type=float, default=38.0, metavar="TEMPC", help="max battery temp C during cooldown")
    vit.add_argument("--cool-timeout", type=float, default=300.0, metavar="SEC", help="cooldown timeout seconds")
    vit.add_argument("--poll-interval", type=float, default=5.0, metavar="SEC", help="cooldown poll interval seconds")
    vit.add_argument("--require-unplugged", action="store_true", help="fail (exit 4) unless USB offline & discharging")
    vit.add_argument("--log", metavar="PATH.jsonl", help="append redacted JSONL samples")
    _add_optional_flag(vit, "--json", action="store_true", help="emit JSON output")


def register_bench_cli(sub: argparse._SubParsersAction, device_parent: argparse.ArgumentParser) -> None:
    bnc = sub.add_parser("bench", help="run a device command gated by thermal, power, and fault checks",
                         parents=[device_parent])
    bnc.add_argument("--package", help="target Android package for gfxinfo framestats")
    bnc.add_argument("--wait-cool", type=float, metavar="TEMPC", help="wait until max_soc_c <= TEMPC before running")
    bnc.add_argument("--max-bat", type=float, default=38.0, metavar="TEMPC", help="max battery temp C during cooldown")
    bnc.add_argument("--cool-timeout", type=float, default=300.0, metavar="SEC", help="cooldown timeout seconds")
    bnc.add_argument("--require-unplugged", action="store_true", help="fail (exit 4) unless USB offline & discharging")
    bnc.add_argument("--taskset", metavar="MASK", help="pin device command with CPU affinity mask (0-6 or 0x7f)")
    bnc.add_argument("--brightness", type=int, metavar="LEVEL", help="lock screen_brightness (0-255) during run")
    bnc.add_argument("--sample-interval", type=float, default=0.0, metavar="SEC",
                     help="background vitals polling interval while command runs")
    bnc.add_argument("--no-preflight-faults", action="store_true", help="skip preflight GPU wedge & fault diff checks")
    bnc.add_argument("--log", metavar="PATH.jsonl", help="append redacted JSONL vitals samples")
    bnc.add_argument("--run-dir", metavar="PATH", help="attach vitals & faults summary to <PATH>/run.json")
    _add_optional_flag(bnc, "--no-lock", action="store_true", help="skip optional device lock acquisition")
    _add_optional_flag(bnc, "--json", action="store_true", help="emit JSON output")
    bnc.add_argument("bench_cmd", nargs=argparse.REMAINDER, help="command to execute on device (prefix with --)")


def handle_vitals_cli(adb: Any, args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        if getattr(args, "wait_cool", None) is not None:
            cool_res = wait_for_cool(
                adb,
                max_soc_c=args.wait_cool,
                max_battery_c=args.max_bat,
                timeout_s=args.cool_timeout,
                poll_interval_s=args.poll_interval,
                log_path=args.log,
                collector=lambda a: collect_vitals(a, package=args.package, surface_layer=args.surface_layer),
            )
            sample = cool_res["sample"]
        else:
            sample = collect_vitals(adb, package=args.package, surface_layer=args.surface_layer)
            if args.log:
                append_jsonl(args.log, sample, adb=adb)

        if getattr(args, "require_unplugged", False):
            check_unplugged(sample)

        if getattr(args, "watch", None) is not None:
            interval = max(0.1, float(args.watch))
            while True:
                if as_json:
                    print(json.dumps(sample), flush=True)
                else:
                    print(_format_vitals_human(sample), flush=True)
                time.sleep(interval)
                sample = collect_vitals(adb, package=args.package, surface_layer=args.surface_layer)
                if args.log:
                    append_jsonl(args.log, sample, adb=adb)
                if getattr(args, "require_unplugged", False):
                    check_unplugged(sample)
        else:
            if as_json:
                print(json.dumps(sample, indent=2))
            else:
                print(_format_vitals_human(sample))
            return 0
    except KeyboardInterrupt:
        return 0
    except VitalsGateError as exc:
        msg = redact_text(str(exc), adb)
        if as_json:
            print(json.dumps({"ok": False, "error": msg, "exit_code": exc.exit_code}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return exc.exit_code
    except VitalsError as exc:
        msg = redact_text(str(exc), adb)
        if as_json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 2


def _run_bench_body(
    adb: Any,
    args: argparse.Namespace,
    cmd: list[str],
    *,
    lock_info: dict[str, Any] | None = None,
    lock_dir: str | Path | None = None,
    lock_owner: str | None = None,
    journal_id: str | None = None,
) -> tuple[int, dict]:
    from .faults import LogcatDrain, capture_fault_snapshot, check_stuck_gpu, diff_fault_snapshots
    from .provenance import collect_runtime_provenance

    busy = check_live_busy_processes(adb)
    if busy:
        raise VitalsGateError(f"busy device processes active: {', '.join(busy)}", exit_code=4)

    if getattr(args, "wait_cool", None) is not None:
        wait_for_cool(
            adb,
            max_soc_c=args.wait_cool,
            max_battery_c=args.max_bat,
            timeout_s=args.cool_timeout,
            log_path=args.log,
            collector=lambda a: collect_vitals(a, package=args.package),
        )

    samples: list[dict] = []
    start_sample = collect_vitals(adb, package=args.package)
    samples.append(start_sample)
    if args.log:
        append_jsonl(args.log, start_sample, adb=adb)

    if getattr(args, "require_unplugged", False):
        check_unplugged(start_sample)

    before_faults = None
    gpu_preflight = None
    eff_lock_dir = lock_dir if lock_dir is not None else getattr(args, "lock_dir", None)
    eff_owner = lock_owner if lock_owner is not None else getattr(args, "lock_owner", None)
    use_drain = not getattr(args, "no_preflight_faults", False) and hasattr(adb, "_prefix")
    drain: LogcatDrain | None = None
    stop_evt = threading.Event()
    sample_lock = threading.Lock()
    interval = float(getattr(args, "sample_interval", 0.0) or 0.0)

    def _sampler() -> None:
        while not stop_evt.wait(interval):
            try:
                s = collect_vitals(adb, package=args.package)
                with sample_lock:
                    samples.append(s)
                if args.log:
                    append_jsonl(args.log, s, adb=adb)
            except Exception:
                pass

    sampler_thread: threading.Thread | None = None
    cmd_error: str | None = None
    cmd_stdout = ""
    cmd_ok = True
    fault_diff = None

    try:
        if not getattr(args, "no_preflight_faults", False):
            gpu_preflight = check_stuck_gpu(adb)
            if gpu_preflight.get("wedged"):
                raise VitalsGateError(
                    f"GPU preflight wedge detected: {', '.join(gpu_preflight.get('reasons', []))}",
                    exit_code=3,
                )
            if use_drain:
                drain = LogcatDrain(adb, lease=lock_info, lock_dir=eff_lock_dir)
                drain.start()
            before_faults = capture_fault_snapshot(adb, logcat_lines=None)

        brightness = getattr(args, "brightness", None)
        use_journal = brightness is not None and lock_info is not None and not getattr(args, "no_lock", False)
        guard_ctx = BrightnessGuard(
            adb,
            target_level=brightness,
            lock_dir=(eff_lock_dir or lock_info.get("lock_dir") or os.environ.get("PHONELAB_LOCK_DIR")) if use_journal else None,
            owner=eff_owner or (str(lock_info.get("owner")) if use_journal and lock_info.get("owner") else None),
            generation=int(lock_info["generation"]) if use_journal and isinstance(lock_info.get("generation"), int) else None,
            journal_id=journal_id if use_journal else None,
        )
        with guard_ctx:
            if interval > 0:
                sampler_thread = threading.Thread(target=_sampler, daemon=True)
                sampler_thread.start()
            try:
                cmd_stdout = adb.shell(*cmd, timeout=max(60.0, float(getattr(args, "cool_timeout", 300.0))))
            except Exception as exc:
                cmd_ok = False
                cmd_error = redact_text(str(exc), adb)
            finally:
                stop_evt.set()
                if sampler_thread is not None:
                    sampler_thread.join(timeout=2.0)

        end_sample = collect_vitals(adb, package=args.package)
        with sample_lock:
            samples.append(end_sample)
        if args.log:
            append_jsonl(args.log, end_sample, adb=adb)

        if not getattr(args, "no_preflight_faults", False) and before_faults is not None:
            after_faults = capture_fault_snapshot(adb, logcat_lines=None, logcat_drain=drain)
            fault_diff = diff_fault_snapshots(before_faults, after_faults)
    finally:
        if drain is not None:
            drain.stop()

    summary = summarize_vitals(samples)

    if getattr(args, "run_dir", None):
        attach_to_run_json(args.run_dir, vitals=summary, faults=fault_diff, adb=adb)

    faults_clean = fault_diff is None or bool(fault_diff.get("clean"))
    ok = cmd_ok and faults_clean
    exit_code = 0 if ok else (3 if not faults_clean else 1)

    result = redact_obj(
        {
            "ok": ok,
            "command": cmd,
            "cmd_ok": cmd_ok,
            "cmd_error": cmd_error,
            "stdout": cmd_stdout.strip()[:2000] if cmd_stdout else "",
            "gpu_preflight": gpu_preflight,
            "vitals": summary,
            "faults": fault_diff,
            "runtime_provenance": collect_runtime_provenance(redact_paths=False),
        },
        adb,
    )
    return exit_code, result


def handle_bench_cli(adb: Any, args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    raw_cmd = list(getattr(args, "bench_cmd", []) or [])
    if raw_cmd and raw_cmd[0] == "--":
        raw_cmd = raw_cmd[1:]
    if not raw_cmd:
        msg = "bench requires a device command after '--'"
        if as_json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 2

    try:
        cmd = wrap_taskset(raw_cmd, args.taskset) if getattr(args, "taskset", None) else raw_cmd
    except ValueError as exc:
        msg = redact_text(str(exc), adb)
        if as_json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 2

    try:
        try:
            from .handoff import OwnerHandoff  # type: ignore
            from .lock import LockError, device_guard  # type: ignore
        except ImportError:
            OwnerHandoff = None  # type: ignore
            LockError = None  # type: ignore
            device_guard = None  # type: ignore

        if device_guard is not None and not getattr(args, "no_lock", False):
            guard_kwargs: dict[str, Any] = {}
            params = inspect.signature(device_guard).parameters
            if "owner" in params and getattr(args, "lock_owner", None) is not None:
                guard_kwargs["owner"] = args.lock_owner
            if "lock_dir" in params and getattr(args, "lock_dir", None) is not None:
                guard_kwargs["lock_dir"] = args.lock_dir
            if "command" in params:
                guard_kwargs["command"] = "bench"
            if "open_journal_if_fresh" in params and getattr(args, "brightness", None) is not None:
                guard_kwargs["open_journal_if_fresh"] = True
            try:
                with device_guard(adb, **guard_kwargs) as linfo:
                    jid = linfo.get("session_journal_id") if isinstance(linfo, dict) else None
                    exit_code, result = _run_bench_body(
                        adb,
                        args,
                        cmd,
                        lock_info=linfo if isinstance(linfo, dict) else None,
                        lock_dir=getattr(args, "lock_dir", None),
                        lock_owner=getattr(args, "lock_owner", None),
                        journal_id=str(jid) if jid else None,
                    )
            except Exception as exc:
                if OwnerHandoff is not None and isinstance(exc, OwnerHandoff):
                    if as_json:
                        print(json.dumps(exc.to_payload(command="bench"), indent=2))
                    else:
                        print(exc.format_text(), file=sys.stderr)
                    return int(exc.exit_code)
                if LockError is not None and isinstance(exc, LockError):
                    raise VitalsGateError(str(exc), exit_code=int(getattr(exc, "exit_code", 4))) from None
                raise
        else:
            exit_code, result = _run_bench_body(adb, args, cmd)

        if as_json:
            print(json.dumps(result, indent=2))
        else:
            energy = (result.get("vitals") or {}).get("energy") or {}
            print(
                f"bench ok={result['ok']} duration={energy.get('duration_s')}s "
                f"net_mj={energy.get('net_mj')} est_mj={energy.get('estimated_mj')}"
            )
        return exit_code
    except VitalsGateError as exc:
        msg = redact_text(str(exc), adb)
        if as_json:
            print(json.dumps({"ok": False, "error": msg, "exit_code": exc.exit_code}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return exc.exit_code
    except (VitalsError, FileNotFoundError, ValueError) as exc:
        msg = redact_text(str(exc), adb)
        if as_json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 2
