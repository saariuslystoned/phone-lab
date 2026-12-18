"""Thin ADB wrapper: device selection on a shared machine, redaction, screencap."""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
from typing import Sequence

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
EMULATOR_PREFIX = "emulator-"

ADB_TCP_SERIAL_RE = re.compile(
    r"(?<=adb connect )(?!127\.)(?!0\.0\.0\.0)[^\s'\"]+:\d{1,5}"
    r"|(?<=adb -s )(?!127\.)(?!0\.0\.0\.0)[^\s'\"]+:\d{1,5}"
    r"|(?:[A-Za-z0-9._-]+\.)?_adb-tls-(?:connect|pairing)\._tcp(?:\.local)?"
    r"|(?<![\d.])(?!127\.)(?!0\.0\.0\.0)(?:\d{1,3}\.){3}\d{1,3}:\d{1,5}\b"
)

SERIAL_INLINE_RE = re.compile(
    r"(adb\s+-s\s+['\"]?)(?!127\.)(?!0\.0\.0\.0)([^\s'\"]+)(['\"]?)"
    r"|(ANDROID_SERIAL=['\"]?)(?!127\.)(?!0\.0\.0\.0)([^\s'\";]+)(['\"]?)"
    r"|(\[(?:ro\.serialno|ro\.boot\.serialno|persist\.sys\.serialno)\]:\s*\[)([^\]]+)(\])"
    r"|((?:ro\.serialno|ro\.boot\.serialno|persist\.sys\.serialno)\s*[:=]\s*['\"]?)([^\s'\",;\]]+)(['\"]?)"
    r"|(adb:\s+device\s+['\"])(?!127\.)(?!0\.0\.0\.0)([^'\"]+)(['\"])"
)

_WIRELESS_TLS_RE = re.compile(r"(?:^|\.)_adb-tls-(?:connect|pairing)\._tcp(?:\.local)?$")
_HOST_PORT_RE = re.compile(r"^(?:\[[0-9a-fA-F:]+\]|[A-Za-z0-9._-]+):\d{1,5}$")


class AdbError(Exception):
    """ADB failed. Messages never contain a device serial."""


def is_wireless_serial(serial: str) -> bool:
    """True when `serial` is an ADB-over-TCP or TLS mDNS wireless target."""
    s = serial.strip()
    if not s or s.startswith(EMULATOR_PREFIX):
        return False
    return bool(_WIRELESS_TLS_RE.search(s) or _HOST_PORT_RE.match(s))


def _scrub_inline_match(match: re.Match[str]) -> str:
    for idx in (1, 4, 7, 10, 13):
        prefix = match.group(idx)
        if prefix is not None:
            suffix = match.group(idx + 2) or ""
            return f"{prefix}<serial>{suffix}"
    return "<serial>"


def redact_text(text: str, serials: Sequence[str] = ()) -> str:
    """Scrub known serials, wireless ADB endpoints, and inline serial markers from `text`."""
    if not text:
        return text
    out = text
    for serial in sorted({s for s in serials if s}, key=len, reverse=True):
        out = out.replace(serial, "<serial>")
    out = ADB_TCP_SERIAL_RE.sub("<serial>", out)
    out = SERIAL_INLINE_RE.sub(_scrub_inline_match, out)
    return out


def parse_devices(text: str) -> list[dict[str, str]]:
    """Parse `adb devices -l`; only authorized (`device`) rows count.

    Each row carries `serial`, `model` (underscores to spaces), `kind` (`emulator`|`physical`),
    `device` (codename), `product`, and `transport` (`wireless`|`emulator`|`usb`).
    """
    rows = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 2 or parts[1] != "device":
            continue
        row = {"serial": parts[0]}
        for token in parts[2:]:
            if ":" in token:
                key, value = token.split(":", 1)
                row[key] = value
        row["model"] = row.get("model", "unknown").replace("_", " ")
        row["kind"] = "emulator" if row["serial"].startswith(EMULATOR_PREFIX) else "physical"
        row.setdefault("device", "")
        row.setdefault("product", "")
        if row["kind"] == "emulator":
            row["transport"] = "emulator"
        elif is_wireless_serial(row["serial"]):
            row["transport"] = "wireless"
        else:
            row["transport"] = "usb"
        rows.append(row)
    return rows


def normalize_model(name: str) -> str:
    return name.replace("_", " ").strip().casefold()


def device_tag(model: str, *, disambiguator: str | None = None) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", model.casefold()).strip("-") or "unknown"
    if disambiguator:
        digest = hashlib.sha256(disambiguator.encode("utf-8")).hexdigest()[:6]
        return f"{cleaned}-{digest}"
    return cleaned


def describe(devices: list[dict[str, str]]) -> str:
    """Models and kinds only; never a serial."""
    return ", ".join(f"{d['model']} ({d['kind']})" for d in devices) or "none"


class Adb:
    """One device. Selection order: explicit serial, `ANDROID_SERIAL`, then the single physical device.

    Other agents may share the machine with emulators and phones of their own, so emulators are never
    chosen implicitly (`allow_emulators=True` opts in), `model`/`device` narrow the choice, and
    `wireless=True` prefers wireless ADB when a device is attached over both USB and Wi-Fi.
    """

    def __init__(
        self,
        serial: str | None = None,
        adb: str = "adb",
        model: str | None = None,
        allow_emulators: bool = False,
        *,
        device: str | None = None,
        wireless: bool = False,
    ) -> None:
        self.adb = adb
        self.serial = serial or os.environ.get("ANDROID_SERIAL") or None
        self.wanted_model = model
        self.wanted_device = device
        self.allow_emulators = allow_emulators
        self.wireless = wireless
        self.model = "unknown"
        self.tag = "unknown"
        self.kind: str | None = None
        self.transport: str | None = None
        self.device_codename: str = ""
        self.hardware_id: str | None = None
        self.lock_key: str = ""
        self._known_serials: set[str] = {self.serial} if self.serial else set()

    def redact(self, text: str) -> str:
        serials = set(self._known_serials)
        if self.serial:
            serials.add(self.serial)
        return redact_text(text, tuple(serials))

    def _run(self, argv: list[str], timeout: float, binary: bool = False) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(argv, capture_output=True, text=not binary, timeout=timeout)
        except OSError as exc:
            raise AdbError(f"could not start {self.adb}: {self.redact(str(exc))}") from None
        except subprocess.TimeoutExpired:
            raise AdbError(f"adb {argv[-3:][0] if len(argv) > 2 else ''} timed out after {timeout}s") from None

    def _prefix(self) -> list[str]:
        return [self.adb] + (["-s", self.serial] if self.serial else [])

    def _read_prop_for_serial(self, serial: str, prop: str) -> str:
        result = self._run([self.adb, "-s", serial, "shell", "getprop", prop], 10)
        if result.returncode:
            return ""
        return result.stdout.strip()

    def resolve(self) -> "Adb":
        """Pick the device, or verify the requested one. Error messages name models, never serials."""
        from .devices import resolve_device_rows

        rows = parse_devices(self._run([self.adb, "devices", "-l"], 15).stdout)
        for row in rows:
            if row.get("serial") and row.get("kind") != "emulator":
                self._known_serials.add(row["serial"])

        resolved = resolve_device_rows(
            rows,
            serial=self.serial,
            model=self.wanted_model,
            device=self.wanted_device,
            allow_emulators=self.allow_emulators,
            wireless=self.wireless,
            prop_reader=self._read_prop_for_serial,
        )
        self.serial = resolved["serial"]
        self.model = resolved["model"]
        self.kind = resolved["kind"]
        self.transport = resolved["transport"]
        self.tag = resolved["tag"]
        self.device_codename = resolved["codename"]
        self.hardware_id = resolved["hardware_id"]
        self.lock_key = resolved["lock_key"]
        self._known_serials.add(self.serial)
        for alt in resolved["alternate_serials"]:
            self._known_serials.add(alt)
        return self

    def shell(self, *args: str, timeout: float = 15) -> str:
        result = self._run(self._prefix() + ["shell", *args], timeout)
        if result.returncode:
            detail = result.stderr.strip()
            # Activity Manager can print errors to stdout. Don't surface arbitrary shell data.
            if not detail and args[:2] == ("am", "start"):
                detail = result.stdout.strip()
            message = detail or f"exit {result.returncode}"
            raise AdbError(self.redact(f"adb shell {args[0]} failed: {message}")[:500])
        return result.stdout

    def exec_out(self, *args: str, timeout: float = 30) -> bytes:
        return self._run(self._prefix() + ["exec-out", *args], timeout, binary=True).stdout

    def screencap(self, sf_display_id: str, timeout: float = 30) -> bytes | None:
        """PNG bytes of one SurfaceFlinger display, or None when the capture failed."""
        data = self.exec_out("screencap", "-p", "-d", sf_display_id, timeout=timeout)
        return data if data.startswith(PNG_SIGNATURE) else None

    def props(self) -> dict:
        release = self.shell("getprop", "ro.build.version.release").strip()
        sdk = self.shell("getprop", "ro.build.version.sdk").strip()
        return {"android_release": release, "api_level": int(sdk) if sdk.isdigit() else None}
