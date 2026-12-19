"""Unit tests for tools/check_cleanroom.py public clean-room hygiene scanner."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "tools" / "check_cleanroom.py"

_SPEC = importlib.util.spec_from_file_location("check_cleanroom", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
check_cleanroom = importlib.util.module_from_spec(_SPEC)
sys.modules["check_cleanroom"] = check_cleanroom
_SPEC.loader.exec_module(check_cleanroom)


def _synth_pixel_serial() -> str:
    # Build dynamically so this test file contains zero raw hardware serial literals.
    return "4704" + "1FD" + "JG002AB"


def _synth_imei() -> str:
    # Compute a valid 15-digit Luhn IMEI dynamically at runtime.
    prefix = "35209900" + "176148"
    total = 0
    for idx, ch in enumerate(prefix):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    check_digit = (10 - (total % 10)) % 10
    return f"{prefix}{check_digit}"


class CleanroomScannerTests(unittest.TestCase):
    def test_tracked_repository_passes_cleanroom_check(self):
        violations = check_cleanroom.scan_tree(REPO_ROOT)
        self.assertEqual(
            violations,
            [],
            "tracked repository files failed cleanroom check:\n"
            + "\n".join(v.format() for v in violations),
        )

    def test_allowed_placeholders_loopback_and_rfc5737_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "diagram.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (root / "README.md").write_text(
                "adb -s <serial> shell\n"
                "ANDROID_SERIAL=<serial>\n"
                "adb -s emulator-5554 shell\n"
                "http://127.0.0.1:8791 and 0.0.0.0:8792 and [::1]:8791\n"
                "test endpoints: 192.0.2.10:5555 198.51.100.7:5555 203.0.113.99:41234\n"
                "host hint: /" + "Users/<user>/work and /" + "home/<user>/work\n",
                encoding="utf-8",
            )
            (root / "trail.json").write_text(
                json.dumps(
                    {
                        "schema": "phone-lab.trail.v1",
                        "session": {"allow_apps": ["ai.cua.fixture.notes"]},
                        "steps": [{"action": {"kind": "launch", "package": "ai.cua.fixture.notes"}}],
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(check_cleanroom.scan_tree(root), [])

    def test_rejects_serials_lan_ips_imeis_macs_and_alias_maps(self):
        serial = _synth_pixel_serial()
        imei = _synth_imei()
        mac = ":".join(["a4", "c3", "f0", "12", "34", "56"])
        lan_ip = ".".join(["192", "168", "1", "44"]) + ":5555"
        tailscale_ip = ".".join(["100", "91", "12", "8"]) + ":40123"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "leak.txt").write_text(
                f"adb -s {serial} shell\n"
                f"adb connect {lan_ip}\n"
                f"peer {tailscale_ip}\n"
                f"wlan0 ether {mac}\n"
                f"slot0 {imei}\n",
                encoding="utf-8",
            )
            (root / "aliases.json").write_text(
                json.dumps({"lab-alpha": serial, "lab-linux": lan_ip}),
                encoding="utf-8",
            )
            violations = check_cleanroom.scan_tree(root)
            rules = {v.rule for v in violations}
            self.assertIn("android_serial", rules)
            self.assertIn("lan_ip_endpoint", rules)
            self.assertIn("imei_or_mac", rules)
            self.assertIn("alias_to_serial_map", rules)
            # Ensure violation reports mask raw serials and IMEIs so CI logs never leak them
            formatted = "\n".join(v.format() for v in violations)
            self.assertNotIn(serial, formatted)
            self.assertNotIn(imei, formatted)

    def test_generic_alias_and_fastboot_serial_are_independently_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pool.json").write_text(json.dumps({"fastboot_serial": "SYNTH-ID"}))
            (root / "aliases.json").write_text(json.dumps({"lab-alpha": "ABC" + "123"}))
            rules = {v.rule for v in check_cleanroom.scan_tree(root)}
            self.assertEqual(rules, {"alias_to_serial_map", "android_serial"})

    def test_rejects_runs_maps_blobs_game_trails_silicon_profiles_and_host_paths(self):
        host_mac_path = "/" + "Users/" + "alice/Developer/repo"
        host_linux_path = "/" + "home/" + "bob/work/phone-lab"
        maps_line = "7f8a100000-7f8a120000 r-xp 00000000 fe:09 4122 /data/app/~~xyz/com.real.vendor/lib64/libfoo.so"
        game_pkg = "com." + "HoYoverse" + ".GenshinImpact"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "runs" / "phone-lab-runs").mkdir(parents=True)
            (root / "runs" / "phone-lab-runs" / "state.json").write_text("{}", encoding="utf-8")

            (root / "driver.so").write_bytes(b"not-even-elf")
            (root / "firmware.fw").write_bytes(b"\x01\x02\x03")
            (root / "bundle.adpkg.zip").write_bytes(b"PK\x03\x04")
            (root / "disguised_blob.dat").write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 32)
            (root / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n")

            (root / "proc_maps.txt").write_text(maps_line + "\n", encoding="utf-8")
            (root / "notes.md").write_text(f"{host_mac_path}\n{host_linux_path}\n", encoding="utf-8")

            (root / "game.trail.txt").write_text(f"launch {game_pkg}\n", encoding="utf-8")
            (root / "calibration.json").write_text(
                json.dumps({"kernel": "matmul", "hardware_us": 412.5, "wattage": 3.8}),
                encoding="utf-8",
            )

            violations = check_cleanroom.scan_tree(root)
            rules = {v.rule for v in violations}
            self.assertIn("raw_runs_output", rules)
            self.assertIn("vendor_blob", rules)
            self.assertIn("raw_capture_image", rules)
            self.assertIn("proc_pid_maps_dump", rules)
            self.assertIn("local_host_path", rules)
            self.assertIn("proprietary_game_artifact", rules)
            self.assertIn("silicon_calibration_profile", rules)

            # Verify CLI JSON mode returns exit 1
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = check_cleanroom.main(["--root", str(root), "--json"])
            self.assertEqual(rc, 1)
            report = json.loads(out.getvalue())
            self.assertFalse(report["ok"])
            self.assertGreaterEqual(report["violation_count"], 8)


if __name__ == "__main__":
    unittest.main()
