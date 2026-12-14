"""Device inventory, USB/wireless deduplication, alias matching, and wireless ADB helpers."""
from __future__ import annotations

import hashlib
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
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


@dataclass
class DeviceRecord:
    """One logical Android device (USB and wireless transports merged when they share hardware serial)."""

    model: str
    kind: str
    transport: str
    codename: str = ""
    product: str = ""
    tag: str = "unknown"
    hardware_id: str = ""
    lock_key: str = ""
    transports: tuple[str, ...] = ()
    serial: str = field(default="", repr=False)
    alternate_serials: tuple[str, ...] = field(default=(), repr=False)

    def to_public_dict(self) -> dict[str, Any]:
        """Serializable metadata safe for logs, manifests, and `--json` output (never exposes serials)."""
        return {
            "model": self.model,
            "kind": self.kind,
            "transport": self.transport,
            "transports": list(self.transports) or [self.transport],
            "codename": self.codename,
            "product": self.product,
            "tag": self.tag,
            "hardware_id": self.hardware_id,
        }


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
    """Resolve a friendly query (`rango`, `kodiak`, `yogi`, `mustang`, model, or tag) against `records`."""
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


def list_devices(
    adb_bin: str = "adb",
    *,
    allow_emulators: bool = True,
    prefer_wireless: bool = False,
) -> list[DeviceRecord]:
    """Query `adb devices -l` and return deduplicated `DeviceRecord` objects."""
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
    return records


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
