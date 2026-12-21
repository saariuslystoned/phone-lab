"""Device inventory, USB/wireless/fastboot/SSH pool discovery, alias matching, and wireless ADB helpers."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from .adb import (
    Adb,
    AdbError,
    device_tag,
    normalize_model,
    parse_devices,
    redact_text,
)

PropReader = Callable[[str, str], str]

VALID_POOL_MODES = frozenset({"adb", "fastboot", "ssh"})
_FASTBOOT_PRODUCT_RE = re.compile(
    r"^(?:\(bootloader\)\s*)?product\s*:\s*([A-Za-z0-9._-]+)\s*$",
    re.M,
)


@dataclass
class DeviceRecord:
    """One logical device (ADB USB/wireless merged; fastboot and SSH pool entries supported)."""

    model: str
    kind: str
    transport: str
    codename: str = ""
    product: str = ""
    tag: str = "unknown"
    hardware_id: str = ""
    lock_key: str = ""
    host: str = ""
    mode: str = "adb"
    online: bool = True
    transports: tuple[str, ...] = ()
    serial: str = field(default="", repr=False)
    alternate_serials: tuple[str, ...] = field(default=(), repr=False)

    def to_public_dict(self) -> dict[str, Any]:
        """Serializable metadata safe for logs, manifests, and `--json` output (never exposes serials or SSH targets)."""
        out: dict[str, Any] = {
            "model": self.model,
            "kind": self.kind,
            "transport": self.transport,
            "transports": list(self.transports) or [self.transport],
            "codename": self.codename,
            "product": self.product,
            "tag": self.tag,
            "hardware_id": self.hardware_id,
            "mode": self.mode,
            "online": self.online,
        }
        if self.lock_key:
            out["lock_key"] = self.lock_key
        if self.host:
            out["host"] = self.host
        return out


@dataclass
class PoolDeviceEntry:
    """One locally configured device entry from `pool.json` (never prints `ssh_target` or `serial`)."""

    alias: str
    mode: str
    model: str = ""
    codename: str = ""
    product: str = ""
    role: str = "personal"
    ssh_target: str = field(default="", repr=False)
    ssh_strict_host_key_checking: bool = True
    serial: str = field(default="", repr=False)
    os_role: str = ""
    preferred_slot: str = ""
    adb_serial: str = field(default="", repr=False)
    fastboot_serial: str = field(default="", repr=False)


@dataclass
class PoolConfig:
    """Local non-secret pool registry (`PHONELAB_POOL_CONFIG` or `~/.config/phonelab/pool.json`)."""

    host: str = ""
    devices: tuple[PoolDeviceEntry, ...] = ()


def _hardware_id(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:8]


def _norm_alias(value: str) -> str:
    return re.sub(r"[\s_-]+", " ", value).strip().casefold()


def _read_hw_serial(row: dict[str, str], prop_reader: PropReader | None) -> str:
    if prop_reader is None or row.get("kind") == "emulator":
        return row["serial"]
    for prop in ("ro.serialno", "ro.boot.serialno"):
        try:
            val = (prop_reader(row["serial"], prop) or "").strip()
        except Exception:
            val = ""
        if val and val.lower() != "unknown":
            return val
    return row["serial"]


def deduplicate_devices(
    rows: Sequence[dict[str, str]],
    *,
    prop_reader: PropReader | None = None,
    prefer_wireless: bool = False,
) -> list[DeviceRecord]:
    """Merge USB and wireless ADB rows belonging to the same physical device.

    Only queries `prop_reader` (`ro.serialno` / `ro.boot.serialno`) when a wireless row is present
    alongside other physical rows so static single-transport mocks never incur extra `adb shell` calls.
    Automatically appends a 6-hex disambiguator to `tag` when multiple distinct devices share a model.
    """
    physical_rows = [r for r in rows if r.get("kind") != "emulator"]
    has_wireless = any(r.get("transport") == "wireless" for r in physical_rows)
    should_probe = prop_reader is not None and has_wireless and len(physical_rows) > 1

    groups: dict[str, list[dict[str, str]]] = {}
    group_order: list[str] = []
    for row in rows:
        if should_probe and row.get("kind") != "emulator":
            hw_serial = _read_hw_serial(row, prop_reader)
        else:
            hw_serial = row["serial"]
        if hw_serial not in groups:
            groups[hw_serial] = []
            group_order.append(hw_serial)
        groups[hw_serial].append(row)

    preferred = "wireless" if prefer_wireless else "usb"
    records: list[DeviceRecord] = []
    for hw_serial in group_order:
        members = groups[hw_serial]
        ordered = sorted(
            members,
            key=lambda r: (0 if r.get("transport") == preferred else 1),
        )
        primary = ordered[0]
        alternates = tuple(r["serial"] for r in ordered[1:] if r["serial"] != primary["serial"])
        seen_transports: list[str] = []
        for r in ordered:
            t = r.get("transport", "usb")
            if t not in seen_transports:
                seen_transports.append(t)

        model = next((r["model"] for r in ordered if r.get("model") and r["model"] != "unknown"), primary["model"])
        codename = next((r.get("device", "") for r in ordered if r.get("device")), "")
        product = next((r.get("product", "") for r in ordered if r.get("product")), "")
        records.append(
            DeviceRecord(
                model=model,
                kind=primary.get("kind", "physical"),
                transport=primary.get("transport", "usb"),
                codename=codename,
                product=product,
                tag=device_tag(model),
                hardware_id=_hardware_id(hw_serial),
                transports=tuple(seen_transports),
                serial=primary["serial"],
                alternate_serials=alternates,
            )
        )

    tag_counts = Counter(rec.tag for rec in records)
    codename_counts = Counter(_norm_alias(rec.codename) for rec in records if rec.codename)
    for rec in records:
        if tag_counts[rec.tag] > 1:
            rec.tag = device_tag(rec.model, disambiguator=rec.hardware_id)
        if rec.codename:
            if codename_counts[_norm_alias(rec.codename)] > 1:
                rec.lock_key = device_tag(rec.codename, disambiguator=rec.hardware_id)
            else:
                rec.lock_key = device_tag(rec.codename)
        else:
            rec.lock_key = rec.tag
    return records


def match_device(
    records: Sequence[DeviceRecord],
    query: str,
    *,
    prop_reader: PropReader | None = None,
) -> list[DeviceRecord]:
    """Resolve a friendly query (codename, product, model, tag or hardware ID)."""
    q = _norm_alias(query)
    if not q:
        return []

    def _matches(rec: DeviceRecord) -> bool:
        candidates = (rec.codename, rec.product, rec.model, rec.tag, rec.hardware_id)
        return any(c and _norm_alias(c) == q for c in candidates)

    hits = [rec for rec in records if _matches(rec)]
    if hits or prop_reader is None:
        return hits

    for rec in records:
        if not rec.codename and rec.serial:
            try:
                codename = (prop_reader(rec.serial, "ro.product.device") or "").strip()
            except Exception:
                codename = ""
            if codename:
                rec.codename = codename
    return [rec for rec in records if _matches(rec)]


def describe_records(records: Sequence[DeviceRecord]) -> str:
    """Models and kinds only; never a serial."""
    return ", ".join(f"{r.model} ({r.kind})" for r in records) or "none"


def resolve_device_rows(
    rows: Sequence[dict[str, str]],
    *,
    serial: str | None = None,
    model: str | None = None,
    device: str | None = None,
    allow_emulators: bool = False,
    wireless: bool = False,
    prop_reader: PropReader | None = None,
) -> dict[str, Any]:
    """Select one device from `parse_devices` rows and return resolved attributes."""
    records = deduplicate_devices(rows, prop_reader=prop_reader, prefer_wireless=wireless)

    if serial:
        chosen_rec: DeviceRecord | None = None
        for rec in records:
            if rec.serial == serial or serial in rec.alternate_serials:
                chosen_rec = rec
                break
        if chosen_rec is None:
            raise AdbError(
                f"the requested device is not attached or not authorized; seen: {describe_records(records)}"
            )
        chosen_row = next((r for r in rows if r["serial"] == serial), None)
        chosen_transport = chosen_row["transport"] if chosen_row else chosen_rec.transport
        all_serials = tuple(
            s for s in (chosen_rec.serial, *chosen_rec.alternate_serials) if s and s != serial
        )
        return {
            "serial": serial,
            "model": chosen_rec.model,
            "kind": chosen_rec.kind,
            "transport": chosen_transport,
            "tag": chosen_rec.tag,
            "codename": chosen_rec.codename,
            "hardware_id": chosen_rec.hardware_id,
            "lock_key": chosen_rec.lock_key or chosen_rec.codename or chosen_rec.tag,
            "alternate_serials": all_serials,
        }

    pool = list(records)
    if device:
        pool = match_device(pool, device, prop_reader=prop_reader)
    if model:
        pool = [r for r in pool if normalize_model(r.model) == normalize_model(model)]
    if not allow_emulators:
        pool = [r for r in pool if r.kind == "physical"]
    if wireless and len(pool) > 1:
        wireless_pool = [r for r in pool if r.transport == "wireless"]
        if wireless_pool:
            pool = wireless_pool

    filters = []
    if device:
        filters.append(f"device {device!r}")
    if model:
        filters.append(f"model {model!r}")
    what = ("device" if allow_emulators else "physical device") + (
        f" with {' and '.join(filters)}" if filters else ""
    )

    if not pool:
        hint = ""
        if not allow_emulators and any(r.kind == "emulator" for r in records):
            hint = " (emulators are ignored unless --allow-emulators or --serial is given)"
        raise AdbError(f"no authorized {what} attached; seen: {describe_records(records)}{hint}")
    if len(pool) > 1:
        raise AdbError(
            f"{len(pool)} authorized {what}s attached: {describe_records(pool)}; "
            "pass --serial, --model, --device, or set ANDROID_SERIAL"
        )
    chosen = pool[0]
    return {
        "serial": chosen.serial,
        "model": chosen.model,
        "kind": chosen.kind,
        "transport": chosen.transport,
        "tag": chosen.tag,
        "codename": chosen.codename,
        "hardware_id": chosen.hardware_id,
        "lock_key": chosen.lock_key or chosen.codename or chosen.tag,
        "alternate_serials": chosen.alternate_serials,
    }


def resolve_pool_config_path(pool_config: str | Path | None = None) -> Path:
    """Resolve pool config path: explicit > PHONELAB_POOL_CONFIG > ~/.config/phonelab/pool.json."""
    raw = (
        str(pool_config)
        if pool_config is not None and str(pool_config).strip()
        else os.environ.get("PHONELAB_POOL_CONFIG")
        or str(Path.home() / ".config" / "phonelab" / "pool.json")
    )
    return Path(raw).expanduser()


def load_pool_config(pool_config: str | Path | None = None) -> PoolConfig:
    """Load optional local `pool.json`; missing file returns an empty `PoolConfig`."""
    path = resolve_pool_config_path(pool_config)
    if path.is_symlink():
        raise AdbError(f"pool config must not be a symlink: {path.name}")
    if not path.exists():
        return PoolConfig(host=os.environ.get("PHONELAB_HOST", "").strip())
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AdbError(f"failed to load pool config: {exc}") from None
    if not isinstance(data, dict):
        raise AdbError("pool config must be a JSON object")
    host = str(data.get("host") or os.environ.get("PHONELAB_HOST", "")).strip()
    raw_devices = data.get("devices", [])
    if not isinstance(raw_devices, list):
        raise AdbError("pool config 'devices' must be a list")

    entries: list[PoolDeviceEntry] = []
    for item in raw_devices:
        if not isinstance(item, dict):
            raise AdbError("pool config device entry must be an object")
        alias = str(item.get("alias") or "").strip()
        mode = str(item.get("mode") or "adb").strip().casefold()
        if not alias or any(ch.isspace() for ch in alias):
            raise AdbError("pool config device entry requires a non-empty whitespace-free 'alias'")
        if mode not in VALID_POOL_MODES:
            raise AdbError(f"pool config device entry {alias!r} has unsupported mode {mode!r}")
        ssh_target = str(item.get("ssh_target") or "").strip()
        if ssh_target and (ssh_target.startswith("-") or any(ch.isspace() for ch in ssh_target)):
            raise AdbError(f"pool config device entry {alias!r} has invalid 'ssh_target'")
        if mode == "ssh" and not ssh_target:
            raise AdbError(f"pool config ssh entry {alias!r} requires 'ssh_target'")
        strict_hk = bool(item.get("ssh_strict_host_key_checking", True))
        codename = str(item.get("codename") or alias).strip()
        product = str(item.get("product") or codename).strip()
        model = str(item.get("model") or codename).strip()
        for name, choices in (("role", ("lab", "personal")), ("os_role", ("android", "linux")),
                              ("preferred_slot", ("a", "b"))):
            if name in item and item[name] not in choices:
                raise AdbError(f"pool config {name} must be {' or '.join(choices)}")
        for name in ("serial", "adb_serial", "fastboot_serial"):
            if not isinstance(item.get(name, ""), str):
                raise AdbError(f"pool config {name} must be a string")
        entries.append(
            PoolDeviceEntry(
                alias=alias,
                mode=mode,
                model=model,
                codename=codename,
                product=product,
                role=item.get("role", "personal"),
                os_role=item.get("os_role", ""),
                preferred_slot=item.get("preferred_slot", ""),
                ssh_target=ssh_target,
                ssh_strict_host_key_checking=strict_hk,
                serial=item.get("serial", "").strip(),
                adb_serial=item.get("adb_serial", "").strip(),
                fastboot_serial=item.get("fastboot_serial", "").strip(),
            )
        )
    return PoolConfig(host=host, devices=tuple(entries))


def assert_lab_device(serial: str | None, pool_config: PoolConfig | str | Path | None) -> PoolDeviceEntry:
    """Authorize an exact, unambiguous local identifier. Never discover a device."""
    if not serial or not serial.strip():
        raise AdbError("an explicit --serial is required")
    if serial.startswith(("-", "usb:", "model:", "product:", "device:")) or any(c.isspace() for c in serial):
        raise AdbError("--serial must be an exact device serial, not a transport selector")
    config = pool_config if isinstance(pool_config, PoolConfig) else load_pool_config(pool_config)
    matches = [entry for entry in config.devices
               if serial in (entry.serial, entry.adb_serial, entry.fastboot_serial)]
    if not matches:
        raise AdbError("--serial is not listed in the pool config")
    if len(matches) != 1:
        raise AdbError("--serial is ambiguous in the pool config")
    if matches[0].role != "lab":
        raise AdbError("refusing non-lab device: explicit role 'lab' required")
    return matches[0]


def parse_fastboot_devices(text: str) -> list[dict[str, str]]:
    """Parse `fastboot devices` output into raw `{serial, state}` rows."""
    rows: list[dict[str, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1].casefold()
        if state != "fastboot":
            continue
        rows.append({"serial": serial, "state": "fastboot"})
    return rows


def _read_fastboot_product(serial: str, fastboot_bin: str = "fastboot", *, timeout: float = 3.0) -> str:
    try:
        proc = subprocess.run(
            [fastboot_bin, "-s", serial, "getvar", "product"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
    match = _FASTBOOT_PRODUCT_RE.search(combined)
    return match.group(1).strip() if match else ""


def _probe_ssh_entry(entry: PoolDeviceEntry, ssh_bin: str = "ssh", *, timeout: float = 3.0) -> bool:
    if not entry.ssh_target:
        return False
    cmd = [ssh_bin, "-o", "BatchMode=yes", "-o", "ConnectTimeout=2"]
    if not entry.ssh_strict_host_key_checking:
        cmd.extend(["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"])
    cmd.extend(["--", entry.ssh_target, "true"])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def list_fastboot_devices(
    fastboot_bin: str = "fastboot",
    *,
    probe_product: bool = True,
    pool_entries: Sequence[PoolDeviceEntry] = (),
    host: str = "",
) -> list[DeviceRecord]:
    """Query `fastboot devices`; returns `[]` cleanly when `fastboot` is missing or fails."""
    try:
        proc = subprocess.run([fastboot_bin, "devices"], capture_output=True, text=True, timeout=5.0)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []

    by_serial = {e.fastboot_serial or e.serial: e for e in pool_entries if e.fastboot_serial or e.serial}
    records: list[DeviceRecord] = []
    for row in parse_fastboot_devices(proc.stdout):
        fb_serial = row["serial"]
        matched = by_serial.get(fb_serial)
        product = _read_fastboot_product(fb_serial, fastboot_bin=fastboot_bin) if probe_product else ""
        if not product and matched:
            product = matched.product or matched.codename
        if not matched and product:
            norm_p = _norm_alias(product)
            matched = next(
                (e for e in pool_entries if _norm_alias(e.codename) == norm_p or _norm_alias(e.product) == norm_p),
                None,
            )
        codename = (matched.codename if matched and matched.codename else product)
        model = (matched.model if matched and matched.model else (product or "fastboot-device"))
        hw_id = _hardware_id(fb_serial)
        tag = device_tag(model)
        lock_key = device_tag(codename) if codename else tag
        records.append(
            DeviceRecord(
                model=model,
                kind="physical",
                transport="fastboot",
                codename=codename,
                product=product or codename,
                tag=tag,
                hardware_id=hw_id,
                lock_key=lock_key,
                host=host,
                mode="fastboot",
                online=True,
                transports=("fastboot",),
                serial=fb_serial,
            )
        )
    return records


def list_devices(
    adb_bin: str = "adb",
    *,
    allow_emulators: bool = True,
    prefer_wireless: bool = False,
    include_fastboot: bool = False,
    include_pool: bool = False,
    pool_config: str | Path | None = None,
    host: str | None = None,
    fastboot_bin: str = "fastboot",
    ssh_bin: str = "ssh",
    probe_ssh: bool = True,
) -> list[DeviceRecord]:
    """Query `adb devices -l` and optionally merge `fastboot` and local `pool.json` SSH devices."""
    cfg = load_pool_config(pool_config) if include_pool else PoolConfig(host=os.environ.get("PHONELAB_HOST", "").strip())
    eff_host = (host if host is not None else cfg.host).strip()

    adb = Adb(adb=adb_bin)
    proc = adb._run([adb_bin, "devices", "-l"], 15)
    if proc.returncode:
        raise AdbError(adb.redact(f"adb devices failed: {(proc.stderr or proc.stdout).strip()[:200]}"))
    rows = parse_devices(proc.stdout)
    records = deduplicate_devices(
        rows,
        prop_reader=adb._read_prop_for_serial,
        prefer_wireless=prefer_wireless,
    )
    if not allow_emulators:
        records = [r for r in records if r.kind == "physical"]
    for rec in records:
        rec.host = eff_host
        rec.mode = "adb"

    seen_keys = {_norm_alias(r.lock_key) for r in records if r.lock_key}
    seen_hw = {r.hardware_id for r in records if r.hardware_id}

    if include_fastboot or include_pool:
        for fb in list_fastboot_devices(
            fastboot_bin=fastboot_bin,
            pool_entries=cfg.devices,
            host=eff_host,
        ):
            fb_key = _norm_alias(fb.lock_key)
            if (fb.hardware_id and fb.hardware_id in seen_hw) or (fb_key and fb_key in seen_keys):
                for existing in records:
                    if existing.hardware_id == fb.hardware_id or _norm_alias(existing.lock_key) == fb_key:
                        if "fastboot" not in existing.transports:
                            existing.transports = (*existing.transports, "fastboot")
                        break
                continue
            records.append(fb)
            if fb_key:
                seen_keys.add(fb_key)
            if fb.hardware_id:
                seen_hw.add(fb.hardware_id)

    if include_pool:
        for entry in cfg.devices:
            if entry.mode != "ssh":
                continue
            norm_alias = _norm_alias(entry.codename or entry.alias)
            if norm_alias and norm_alias in seen_keys:
                continue
            online = _probe_ssh_entry(entry, ssh_bin=ssh_bin) if probe_ssh else True
            hw_seed = entry.serial or f"{eff_host}:{entry.alias}:{entry.codename}"
            lock_key = device_tag(entry.codename or entry.alias)
            records.append(
                DeviceRecord(
                    model=entry.model or entry.codename or entry.alias,
                    kind="physical",
                    transport="ssh",
                    codename=entry.codename or entry.alias,
                    product=entry.product or entry.codename or entry.alias,
                    tag=device_tag(entry.model or entry.alias),
                    hardware_id=_hardware_id(hw_seed),
                    lock_key=lock_key,
                    host=eff_host,
                    mode="ssh",
                    online=online,
                    transports=("ssh",),
                    serial=entry.serial,
                )
            )
            if norm_alias:
                seen_keys.add(norm_alias)

    return records


def resolve_pool_entry(
    *,
    query: str | None = None,
    serial: str | None = None,
    pool_config: PoolConfig | str | Path | None = None,
) -> PoolDeviceEntry | None:
    """Resolve `query` or `serial` unambiguously against `pool.json`; raise `AdbError` on ambiguity."""
    cfg = pool_config if isinstance(pool_config, PoolConfig) else load_pool_config(pool_config)
    if serial:
        s_clean = serial.strip()
        matches = [
            entry
            for entry in cfg.devices
            if s_clean in (entry.serial, entry.adb_serial, entry.fastboot_serial)
        ]
        if len(matches) > 1:
            raise AdbError("ambiguous device selector: serial matches multiple pool entries")
        return matches[0] if matches else None

    if not query:
        return None
    q = _norm_alias(query)
    if not q:
        return None
    matches = []
    for entry in cfg.devices:
        candidates = (
            entry.alias,
            entry.codename,
            entry.product,
            entry.model,
            device_tag(entry.codename or entry.alias),
            device_tag(entry.model),
        )
        if any(c and _norm_alias(c) == q for c in candidates):
            matches.append(entry)
    if len(matches) > 1:
        names = ", ".join(m.alias for m in matches)
        raise AdbError(f"ambiguous device selector {query!r} matches multiple pool entries: {names}")
    return matches[0] if matches else None


def assert_lab_role_for_exec(
    *,
    device_key: str | None = None,
    query: str | None = None,
    serial: str | None = None,
    pool_config: PoolConfig | str | Path | None = None,
) -> PoolDeviceEntry:
    """Authorize arbitrary child-command execution (`lock run`) strictly for explicit `role == 'lab'` entries."""
    cfg = pool_config if isinstance(pool_config, PoolConfig) else load_pool_config(pool_config)
    entry: PoolDeviceEntry | None = None
    if serial:
        entry = resolve_pool_entry(serial=serial, pool_config=cfg)
    if entry is None and query:
        entry = resolve_pool_entry(query=query, pool_config=cfg)
    if entry is None and device_key:
        entry = resolve_pool_entry(query=device_key, pool_config=cfg)
    if entry is None:
        raise AdbError(
            "arbitrary command execution requires an explicit role='lab' entry in pool.json "
            "(unlisted devices default to 'personal')"
        )
    if entry.role != "lab":
        raise AdbError(
            f"arbitrary command execution refused for {entry.alias!r} (role={entry.role!r}): "
            "personal devices accept only policy-checked operations"
        )
    return entry


def resolve_pool_lock_key(
    query: str,
    *,
    pool_config: str | Path | None = None,
    fastboot_bin: str = "fastboot",
) -> str | None:
    """Resolve `query` unambiguously to a safe lock key across configured `pool.json` and `fastboot` entries."""
    cfg = load_pool_config(pool_config)
    q = _norm_alias(query)
    if not q:
        return None
    entry = resolve_pool_entry(query=query, pool_config=cfg)
    if entry is not None:
        return device_tag(entry.codename or entry.alias)
    fb_hits = [
        fb
        for fb in list_fastboot_devices(fastboot_bin=fastboot_bin, pool_entries=cfg.devices, host=cfg.host)
        if match_device([fb], query)
    ]
    if len(fb_hits) > 1:
        raise AdbError(f"ambiguous device selector {query!r} matches {len(fb_hits)} fastboot devices")
    if fb_hits:
        return fb_hits[0].lock_key
    return None


def enable_tcpip(adb: Adb, port: int = 5555) -> dict[str, Any]:
    """Switch the resolved USB device into ADB-over-TCP mode on `port`."""
    if not (1 <= int(port) <= 65535):
        raise AdbError(f"invalid TCP/IP port: {port}")
    proc = adb._run(adb._prefix() + ["tcpip", str(port)], 15)
    combined = (proc.stdout + " " + proc.stderr).strip()
    if proc.returncode:
        raise AdbError(adb.redact(f"adb tcpip {port} failed: {combined[:200]}"))
    return {
        "ok": True,
        "port": int(port),
        "device": adb.tag,
        "message": adb.redact(combined or f"restarting in TCP mode port: {port}"),
    }


def _run_adb_host(argv: list[str], secrets: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except OSError as exc:
        raise AdbError(redact_text(f"could not start {argv[0]}: {exc}", secrets)) from None
    except subprocess.TimeoutExpired:
        raise AdbError(f"adb {argv[1] if len(argv) > 1 else ''} timed out after {timeout}s") from None


def _target_secrets(target: str) -> tuple[str, ...]:
    items = [target]
    if ":" in target:
        host = target.rsplit(":", 1)[0]
        if host and host not in ("127.0.0.1", "0.0.0.0", "localhost"):
            items.append(host)
            stripped = host.strip("[]")
            if stripped and stripped != host and stripped not in ("127.0.0.1", "0.0.0.0", "localhost"):
                items.append(stripped)
    return tuple(items)


def connect_wireless(target: str, adb_bin: str = "adb", *, timeout: float = 15) -> dict[str, Any]:
    """Connect to an ADB-over-TCP/TLS endpoint. Redacts the endpoint from all outputs."""
    clean = target.strip()
    if not clean or any(ch.isspace() for ch in clean):
        raise AdbError("invalid wireless target")
    secrets = _target_secrets(clean)
    proc = _run_adb_host([adb_bin, "connect", clean], secrets, timeout)
    combined = (proc.stdout + " " + proc.stderr).strip()
    redacted = redact_text(combined, secrets)
    lowered = combined.casefold()
    if proc.returncode or "failed to connect" in lowered or "unable to connect" in lowered or "cannot connect" in lowered:
        raise AdbError(f"adb connect failed: {redacted[:200]}")
    return {
        "ok": True,
        "target": "<serial>",
        "message": redacted or "connected to <serial>",
    }


def pair_wireless(target: str, code: str, adb_bin: str = "adb", *, timeout: float = 15) -> dict[str, Any]:
    """Pair with a wireless debugging endpoint using `code`. Redacts both endpoint and code."""
    clean_target = target.strip()
    clean_code = code.strip()
    if not clean_target or any(ch.isspace() for ch in clean_target):
        raise AdbError("invalid pairing target")
    if not clean_code or any(ch.isspace() for ch in clean_code):
        raise AdbError("invalid pairing code")
    secrets = (*_target_secrets(clean_target), clean_code)
    proc = _run_adb_host([adb_bin, "pair", clean_target, clean_code], secrets, timeout)
    combined = (proc.stdout + " " + proc.stderr).strip()
    redacted = redact_text(combined, secrets)
    lowered = combined.casefold()
    if proc.returncode or "failed" in lowered or "error" in lowered:
        raise AdbError(f"adb pair failed: {redacted[:200]}")
    return {
        "ok": True,
        "target": "<serial>",
        "message": redacted or "successfully paired with <serial>",
    }
