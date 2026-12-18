#!/usr/bin/env python3
"""Stdlib-only public clean-room hygiene check for `phone-lab`.

Scans tracked git files (or a target directory tree) and rejects:
- Real Android USB/wireless TLS serials and non-test LAN `IP:port` endpoints
  (allowing `<serial>` placeholders, loopback, and RFC-5737 / RFC-3849 test nets)
- IMEIs and MAC addresses
- Alias-to-serial maps (`kodiak`, `yogi`, `mustang`, `rango` -> serial / IP)
- Raw `runs/` or `*-runs/` outputs and non-doc screen captures
- `/proc/<pid>/maps` memory-map dumps
- Proprietary game trails, captures, or ROM artifacts
- Vendor binaries and blobs (`.so`, `.ko`, `.fw`, `.apk`, `.adpkg.zip`, ELF/DEX)
- Silicon calibration / cliff / wattage LUT profiles
- Local host user paths (`/<Users>/<user>` or `/<home>/<user>`)
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent

_RFC5737_NETS = (
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
)
_RFC3849_NET = ipaddress.IPv6Network("2001:db8::/32")

_VENDOR_BLOB_SUFFIXES = (
    ".adpkg.zip",
    ".so",
    ".ko",
    ".fw",
    ".apk",
    ".dex",
    ".oat",
    ".vdex",
    ".elf",
)
_GAME_CAPTURE_SUFFIXES = (
    ".nsp",
    ".xci",
    ".wbfs",
    ".rvz",
    ".iso",
    ".mp4",
    ".mkv",
    ".h264",
    ".webm",
)
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg")

_SILICON_FILENAME_RE = re.compile(
    r"(?:silicon[_-]?profile|calibration[_-]?profile|cliff[_-]?corpus|"
    r"wattage[_-]?lut|opp[_-]?voltage|dvfs[_-]?lut)",
    re.I,
)
_SILICON_JSON_KEYS = frozenset(
    {
        "silicon_profile",
        "calibration_profile",
        "opp_voltage_table",
        "wattage_lut",
        "cliff_corpus",
    }
)

_ALLOWED_TRAIL_PACKAGE_PREFIXES = ("ai.cua.", "com.example.")
_ALLOWED_TRAIL_PACKAGES = frozenset({"android", "com.android.settings"})
_PROPRIETARY_GAME_PKG_RE = re.compile(
    r"\bcom\.(?:HoYoverse|miHoYo|activision|tencent|epicgames|roblox|mojang|"
    r"supercell|riotgames|pubg|garena|netmarble|nexon|bandainamcoent|"
    r"square_enix|capcom|konami|sega|ubisoft|ea\.game)\.[A-Za-z0-9_.]+\b",
    re.I,
)

_HOST_PATH_RE = re.compile(r"/(?:Users|home)/(?!<)[A-Za-z0-9._-]+")
_IPV4_PORT_RE = re.compile(r"(?<![A-Za-z0-9.])(\d{1,3}(?:\.\d{1,3}){3}):(\d{1,5})\b")
_IPV6_PORT_RE = re.compile(r"\[([0-9A-Fa-f:]+)\]:(\d{1,5})\b")
_MAC_RE = re.compile(
    r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:])"
    r"|(?<![0-9A-Fa-f-])(?:[0-9A-Fa-f]{2}-){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f-])"
)
_IMEI_EXPLICIT_RE = re.compile(r"\bimei\s*[:=]\s*['\"]?(\d{14,16})\b", re.I)
_IMEI_15D_RE = re.compile(r"(?<!\d)(\d{15})(?!\d)")

_PROC_MAPS_LINE_RE = re.compile(
    r"^\s*['\"]?[0-9a-f]{8,16}-[0-9a-f]{8,16}\s+[r-][w-][x-][ps]\s+"
    r"[0-9a-f]+\s+[0-9a-f]{1,2}:[0-9a-f]{1,2}\s+\d+\s+(/\S+)"
)
_SYNTH_MAPS_PATH_PREFIXES = (
    "/data/data/com.example.",
    "/system/lib",
    "/vendor/lib64/hw/vulkan.adreno.so",
    "/data/local/tmp/libvulkan_swiftshader.so",
)

_ALIAS_MAP_RE = re.compile(
    r"""(?:^|[{,\s"'])(kodiak|yogi|mustang|rango)["']?\s*(?::|=|->|=>)\s*["']([A-Za-z0-9._:-]{6,})["']"""
    r"""|(?:^|\s)(kodiak|yogi|mustang|rango)\s*(?:=|->|=>)\s*([A-Za-z0-9._:-]{6,})""",
    re.I,
)
_BENIGN_ALIAS_TARGETS = frozenset(
    {
        "kodiak",
        "yogi",
        "mustang",
        "rango",
        "physical",
        "wireless",
        "emulator",
        "unknown",
    }
)

_TLS_SERIAL_RE = re.compile(r"\badb-([A-Za-z0-9._-]+)\._adb-tls-(?:connect|pairing)\._tcp\b")
_SERIAL_CONTEXT_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\badb\s+-s\s+['\"]?([A-Za-z0-9.<>{}$_:-]+)"),
    re.compile(r"\bANDROID_SERIAL\s*=\s*['\"]?([A-Za-z0-9.<>{}$_:-]+)"),
    re.compile(r"\b(?:ro\.serialno|ro\.boot\.serialno|persist\.sys\.serialno)\s*[:=]\s*\[?['\"]?([A-Za-z0-9.<>{}$_:-]+)"),
    re.compile(r'"(?:adb_serial|usb_serial|device_serial|wireless_serial)"\s*:\s*"([^"]+)"'),
    re.compile(r"^\s*([A-Za-z0-9._:-]{6,})\s+device\s+usb:[0-9.-]+"),
)
_PIXEL_HW_SERIAL_RE = re.compile(r"\b\d{4}[0-9A-Z](?:FD|FF|FA|FZ)[A-Z0-9]{7}\b")

_SYNTH_SERIAL_MARKERS = (
    "FAKE",
    "SYNTH",
    "TEST",
    "MOCK",
    "DUMMY",
    "SECRET",
    "STAGING",
    "EXAMPLE",
    "1A2B3C4D5E6F",
    "9Z8Y7X6W5V4U",
    "999XYZ",
)


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule: str
    detail: str

    def format(self) -> str:
        loc = f"{self.path}:{self.line}" if self.line > 0 else self.path
        return f"{loc}: [{self.rule}] {self.detail}"


def _mask_token(token: str) -> str:
    if len(token) <= 6:
        return "<redacted>"
    return f"{token[:3]}...{token[-2:]}"


def _is_allowed_ipv4(ip_text: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip_text)
    except ValueError:
        return True
    if addr == ipaddress.IPv4Address("0.0.0.0") or addr.is_loopback:
        return True
    return any(addr in net for net in _RFC5737_NETS)


def _is_allowed_ipv6(ip_text: str) -> bool:
    try:
        addr = ipaddress.IPv6Address(ip_text)
    except ValueError:
        return True
    if addr == ipaddress.IPv6Address("::") or addr.is_loopback:
        return True
    return addr in _RFC3849_NET


def _is_luhn_imei(digits: str) -> bool:
    if len(digits) != 15 or not digits.isdigit() or len(set(digits)) == 1:
        return False
    total = 0
    for idx, ch in enumerate(digits):
        n = ord(ch) - 48
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _is_allowed_serial_token(token: str, *, in_tests: bool) -> bool:
    tok = token.strip().strip("'\"[](),;")
    if not tok or len(tok) <= 2:
        return True
    if tok.startswith("<") or tok.endswith(">") or "{" in tok or "}" in tok or tok.startswith("$"):
        return True
    if any(ch in tok for ch in ("(", ")", "[", "]", "\\", "*", "+", "?", "^")):
        return True
    if tok.startswith("emulator-"):
        return True
    if ":" in tok:
        host, _, port = tok.rpartition(":")
        if port.isdigit() and _is_allowed_ipv4(host):
            return True
    upper = tok.upper()
    if in_tests and any(m in upper for m in _SYNTH_SERIAL_MARKERS):
        return True
    return False


def _is_allowed_trail_package(pkg: str) -> bool:
    if pkg in _ALLOWED_TRAIL_PACKAGES:
        return True
    return any(pkg.startswith(pref) for pref in _ALLOWED_TRAIL_PACKAGE_PREFIXES)


def _list_candidate_files(root: Path) -> list[str]:
    git_marker = root / ".git"
    if git_marker.exists():
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0:
            raw = proc.stdout.decode("utf-8", errors="replace")
            return sorted({p for p in raw.split("\x00") if p and (root / p).exists()})

    found: list[str] = []
    skip_dirs = {".git", "__pycache__", ".venv", "node_modules"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        rel_dir = Path(dirpath).relative_to(root)
        for fn in filenames:
            rel = (rel_dir / fn).as_posix() if str(rel_dir) != "." else fn
            found.append(rel)
    return sorted(found)


def _check_json_cleanroom(rel_path: str, data: object) -> list[Violation]:
    violations: list[Violation] = []

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            keys_low = {str(k).lower() for k in node}
            bad_keys = sorted(keys_low & _SILICON_JSON_KEYS)
            if bad_keys:
                violations.append(
                    Violation(rel_path, 1, "silicon_calibration_profile", f"forbidden calibration key(s): {bad_keys}")
                )
            if "hardware_us" in keys_low and "wattage" in keys_low:
                violations.append(
                    Violation(
                        rel_path,
                        1,
                        "silicon_calibration_profile",
                        "forbidden silicon calibration tuple ('hardware_us' + 'wattage')",
                    )
                )
            if node.get("schema") == "phone-lab.trail.v1":
                session = node.get("session") if isinstance(node.get("session"), dict) else {}
                for pkg in session.get("allow_apps") or []:
                    if isinstance(pkg, str) and not _is_allowed_trail_package(pkg):
                        violations.append(
                            Violation(rel_path, 1, "proprietary_game_artifact", f"non-fixture trail package {pkg!r}")
                        )
                for step in node.get("steps") or []:
                    act = step.get("action") if isinstance(step, dict) else None
                    pkg = act.get("package") if isinstance(act, dict) else None
                    if isinstance(pkg, str) and not _is_allowed_trail_package(pkg):
                        violations.append(
                            Violation(rel_path, 1, "proprietary_game_artifact", f"non-fixture trail package {pkg!r}")
                        )
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(data)
    return violations


def scan_file(root: Path, rel_path: str) -> list[Violation]:
    violations: list[Violation] = []
    posix = PurePosixPath(rel_path)
    parts = posix.parts
    low_path = rel_path.lower()
    in_tests = bool(parts and parts[0] == "tests" and posix.suffix == ".py")

    # 1. Raw runs/ or captures/ directories
    if any(p in ("runs", "captures") or p.endswith("-runs") for p in parts[:-1]) or (
        parts and (parts[0] in ("runs", "captures") or parts[0].endswith("-runs"))
    ):
        violations.append(Violation(rel_path, 0, "raw_runs_output", "tracked file inside runs/ or captures/ output tree"))

    # 2. Vendor binaries / blobs by extension
    if any(low_path.endswith(ext) for ext in _VENDOR_BLOB_SUFFIXES):
        violations.append(Violation(rel_path, 0, "vendor_blob", f"forbidden binary/vendor artifact path {posix.name!r}"))

    # 3. Game ROMs / video captures / non-doc screenshots
    if any(low_path.endswith(ext) for ext in _GAME_CAPTURE_SUFFIXES):
        violations.append(
            Violation(rel_path, 0, "proprietary_game_artifact", f"forbidden capture/ROM artifact {posix.name!r}")
        )
    if any(low_path.endswith(ext) for ext in _IMAGE_SUFFIXES) and (not parts or parts[0] != "docs"):
        violations.append(
            Violation(rel_path, 0, "raw_capture_image", "screen capture image tracked outside docs/")
        )

    # 4. Silicon calibration profile filename
    if _SILICON_FILENAME_RE.search(posix.name):
        violations.append(
            Violation(rel_path, 0, "silicon_calibration_profile", f"forbidden silicon profile file {posix.name!r}")
        )

    full_path = root / rel_path
    if not full_path.is_file() or full_path.is_symlink():
        return violations

    try:
        raw = full_path.read_bytes()
    except OSError:
        return violations

    if raw.startswith(b"\x7fELF") or raw.startswith(b"dex\n"):
        violations.append(Violation(rel_path, 0, "vendor_blob", "forbidden ELF/DEX binary header in tracked file"))
        return violations

    if b"\x00" in raw[:8192]:
        return violations

    text = raw.decode("utf-8", errors="replace")

    if low_path.endswith(".json"):
        try:
            parsed_json = json.loads(text)
            violations.extend(_check_json_cleanroom(rel_path, parsed_json))
        except ValueError:
            pass
    elif low_path.endswith(".jsonl"):
        for idx, jl in enumerate(text.splitlines(), 1):
            if not jl.strip():
                continue
            try:
                for v in _check_json_cleanroom(rel_path, json.loads(jl)):
                    violations.append(Violation(v.path, idx, v.rule, v.detail))
            except ValueError:
                pass

    is_trail_script = low_path.endswith(".trail.txt") or ("trails" in parts and low_path.endswith(".txt"))
    maps_line_count = 0

    for lineno, line in enumerate(text.splitlines(), 1):
        # Local host paths (/Users/<name> or /home/<name>)
        m_host = _HOST_PATH_RE.search(line)
        if m_host:
            violations.append(
                Violation(rel_path, lineno, "local_host_path", f"hardcoded local host path {m_host.group(0)!r}")
            )

        # Non-test LAN or routable IPv4:port / [IPv6]:port
        for m_ip4 in _IPV4_PORT_RE.finditer(line):
            ip_str, port_str = m_ip4.group(1), m_ip4.group(2)
            port_num = int(port_str)
            if 1 <= port_num <= 65535 and not _is_allowed_ipv4(ip_str):
                violations.append(
                    Violation(rel_path, lineno, "lan_ip_endpoint", f"disallowed non-test IP:port endpoint {ip_str}:{port_str}")
                )
        for m_ip6 in _IPV6_PORT_RE.finditer(line):
            ip6_str, port6_str = m_ip6.group(1), m_ip6.group(2)
            port6_num = int(port6_str)
            if 1 <= port6_num <= 65535 and not _is_allowed_ipv6(ip6_str):
                violations.append(
                    Violation(rel_path, lineno, "lan_ip_endpoint", f"disallowed non-test IPv6:port endpoint [{ip6_str}]:{port6_str}")
                )

        # MAC addresses and IMEIs
        if _MAC_RE.search(line):
            violations.append(Violation(rel_path, lineno, "imei_or_mac", "hardware MAC address literal detected"))
        m_imei_exp = _IMEI_EXPLICIT_RE.search(line)
        if m_imei_exp:
            violations.append(
                Violation(rel_path, lineno, "imei_or_mac", f"IMEI literal detected ({_mask_token(m_imei_exp.group(1))})")
            )
        else:
            for m_15 in _IMEI_15D_RE.finditer(line):
                if _is_luhn_imei(m_15.group(1)):
                    violations.append(
                        Violation(rel_path, lineno, "imei_or_mac", f"15-digit Luhn IMEI detected ({_mask_token(m_15.group(1))})")
                    )

        # Alias-to-serial / alias-to-IP maps
        for m_alias in _ALIAS_MAP_RE.finditer(line):
            alias = (m_alias.group(1) or m_alias.group(3) or "").lower()
            target = (m_alias.group(2) or m_alias.group(4) or "").strip()
            t_low = target.lower()
            if (
                t_low in _BENIGN_ALIAS_TARGETS
                or t_low.startswith(("pixel-", "pixel_", "rango-", "mustang-", "kodiak-", "yogi-", "<"))
            ):
                continue
            violations.append(
                Violation(
                    rel_path,
                    lineno,
                    "alias_to_serial_map",
                    f"device alias {alias!r} mapped to concrete identifier ({_mask_token(target)})",
                )
            )

        # Wireless mDNS TLS serials & inline/hardware Android serials
        for m_tls in _TLS_SERIAL_RE.finditer(line):
            inst = m_tls.group(1)
            if not any(tag in inst.upper() for tag in _SYNTH_SERIAL_MARKERS):
                violations.append(
                    Violation(rel_path, lineno, "android_serial", f"wireless ADB TLS serial ({_mask_token(inst)})")
                )

        for pat in _SERIAL_CONTEXT_RES:
            for m_ser in pat.finditer(line):
                tok = m_ser.group(1)
                if not _is_allowed_serial_token(tok, in_tests=in_tests):
                    violations.append(
                        Violation(rel_path, lineno, "android_serial", f"concrete Android serial ({_mask_token(tok)})")
                    )

        for m_hw in _PIXEL_HW_SERIAL_RE.finditer(line):
            tok = m_hw.group(0)
            if not _is_allowed_serial_token(tok, in_tests=in_tests):
                violations.append(
                    Violation(rel_path, lineno, "android_serial", f"hardware device serial ({_mask_token(tok)})")
                )

        # /proc/<pid>/maps dumps
        m_maps = _PROC_MAPS_LINE_RE.match(line)
        if m_maps:
            maps_line_count += 1
            mapped_path = m_maps.group(1).rstrip("\\\"'")
            synth_ok = in_tests and any(mapped_path.startswith(p) for p in _SYNTH_MAPS_PATH_PREFIXES)
            if not synth_ok or maps_line_count > 4:
                violations.append(
                    Violation(rel_path, lineno, "proc_pid_maps_dump", "/proc/<pid>/maps memory dump content detected")
                )

        # Proprietary game packages / non-fixture trail scripts
        m_game = _PROPRIETARY_GAME_PKG_RE.search(line)
        if m_game:
            violations.append(
                Violation(
                    rel_path,
                    lineno,
                    "proprietary_game_artifact",
                    f"proprietary game package reference {m_game.group(0)!r}",
                )
            )
        if is_trail_script:
            stripped = line.strip()
            if stripped.startswith("launch "):
                parts_ln = stripped.split()
                if len(parts_ln) >= 2 and not _is_allowed_trail_package(parts_ln[1]):
                    violations.append(
                        Violation(
                            rel_path,
                            lineno,
                            "proprietary_game_artifact",
                            f"non-fixture trail launch package {parts_ln[1]!r}",
                        )
                    )

    return violations


def scan_tree(root: str | Path = REPO_ROOT, *, files: Iterable[str] | None = None) -> list[Violation]:
    """Scan all tracked (or discovered) files under `root` and return clean-room violations."""
    root_path = Path(root).resolve()
    rel_files = sorted(files) if files is not None else _list_candidate_files(root_path)
    all_violations: list[Violation] = []
    for rel in rel_files:
        all_violations.extend(scan_file(root_path, rel))
    return all_violations


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify public clean-room hygiene across tracked files.")
    parser.add_argument("--root", default=str(REPO_ROOT), help="repository or directory root to scan")
    parser.add_argument("--json", action="store_true", help="emit JSON report")
    args = parser.parse_args(list(argv) if argv is not None else None)

    root = Path(args.root).resolve()
    violations = scan_tree(root)
    if args.json:
        print(
            json.dumps(
                {
                    "ok": len(violations) == 0,
                    "violation_count": len(violations),
                    "violations": [
                        {"path": v.path, "line": v.line, "rule": v.rule, "detail": v.detail}
                        for v in violations
                    ],
                },
                indent=2,
            )
        )
    elif violations:
        for v in violations:
            print(f"cleanroom violation: {v.format()}", file=sys.stderr)
        print(f"cleanroom check FAILED ({len(violations)} violation(s))", file=sys.stderr)
    else:
        print("cleanroom check ok (0 violations)")
    return 0 if not violations else 1


if __name__ == "__main__":
    sys.exit(main())
