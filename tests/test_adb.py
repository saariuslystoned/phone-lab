"""Device selection on a shared machine: emulators are never picked implicitly, models pick, serials never leak."""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest import mock

from phonelab.adb import (
    ADB_TCP_SERIAL_RE,
    SERIAL_INLINE_RE,
    Adb,
    AdbError,
    device_tag,
    is_wireless_serial,
    parse_devices,
    redact_text,
)

FOLD = "1A2B3C4D5E6F7G"
OTHER = "9Z8Y7X6W5V4U3T"
WIFI_ENDPOINT = "192.0.2.50:5555"
TLS_ENDPOINT = "adb-TESTTLS123-xyz._adb-tls-connect._tcp"
DEVICES = f"""List of devices attached
{FOLD}         device usb:0-1.4.2 product:lab-alpha model:Pixel_10_Pro_Fold device:lab-alpha transport_id:4
emulator-5554          device product:sdk_gphone64_arm64 model:sdk_gphone64_arm64 device:emu64a transport_id:8
"""
TWO_PHONES = DEVICES + f"{OTHER}         device usb:0-1.3 product:tokay model:Pixel_9 device:tokay transport_id:9\n"
UNAUTHORIZED = f"List of devices attached\n{FOLD}         unauthorized usb:0-1.4.2 transport_id:4\n"


def _adb(text: str, **kwargs) -> Adb:
    adb = Adb(**kwargs)
    adb._run = lambda argv, timeout, binary=False: SimpleNamespace(stdout=text, stderr="", returncode=0)
    return adb


class ParseTests(unittest.TestCase):
    def test_kinds_models_codenames_and_transports(self):
        rows = parse_devices(TWO_PHONES)
        self.assertEqual(
            [(r["model"], r["kind"], r["device"], r["product"], r["transport"]) for r in rows],
            [
                ("Pixel 10 Pro Fold", "physical", "lab-alpha", "lab-alpha", "usb"),
                ("sdk gphone64 arm64", "emulator", "emu64a", "sdk_gphone64_arm64", "emulator"),
                ("Pixel 9", "physical", "tokay", "tokay", "usb"),
            ],
        )

    def test_wireless_rows_parsed_as_wireless_transport(self):
        text = (
            "List of devices attached\n"
            f"{WIFI_ENDPOINT} product:lab-beta model:Pixel_10_Pro_XL device:lab-beta\n"
            f"{WIFI_ENDPOINT} device product:lab-beta model:Pixel_10_Pro_XL device:lab-beta transport_id:5\n"
            f"{TLS_ENDPOINT} device product:lab-alpha model:Pixel_10_Pro_Fold device:lab-alpha transport_id:6\n"
        )
        rows = parse_devices(text)
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["transport"] for r in rows], ["wireless", "wireless"])
        self.assertTrue(is_wireless_serial(WIFI_ENDPOINT))
        self.assertTrue(is_wireless_serial(TLS_ENDPOINT))
        self.assertTrue(is_wireless_serial("_adb-tls-pairing._tcp"))
        self.assertFalse(is_wireless_serial(FOLD))
        self.assertFalse(is_wireless_serial("emulator-5554"))

    def test_unauthorized_rows_are_skipped(self):
        self.assertEqual(parse_devices(UNAUTHORIZED), [])


class DeviceTagTests(unittest.TestCase):
    def test_device_tag_cases(self):
        self.assertEqual(device_tag("Pixel 10 Pro Fold"), "pixel-10-pro-fold")
        self.assertEqual(device_tag("Pixel_9"), "pixel-9")
        self.assertEqual(device_tag("sdk gphone64 arm64"), "sdk-gphone64-arm64")
        self.assertEqual(device_tag(""), "unknown")
        self.assertEqual(device_tag("  --  "), "unknown")

    def test_device_tag_disambiguator(self):
        t1 = device_tag("Pixel 10 Pro Fold", disambiguator="hw-one")
        t2 = device_tag("Pixel 10 Pro Fold", disambiguator="hw-two")
        self.assertTrue(t1.startswith("pixel-10-pro-fold-"))
        self.assertEqual(len(t1), len("pixel-10-pro-fold-") + 6)
        self.assertNotEqual(t1, t2)
        self.assertEqual(t1, device_tag("Pixel 10 Pro Fold", disambiguator="hw-one"))


class RedactionTests(unittest.TestCase):
    def test_adb_tcp_serial_re_and_loopback_preservation(self):
        sample = (
            f"adb connect {WIFI_ENDPOINT} ok; adb -s 198.51.100.77:5555 shell; "
            f"seen {TLS_ENDPOINT} and _adb-tls-pairing._tcp and 192.0.2.127:41234; "
            "viewer on http://127.0.0.1:8791 and 0.0.0.0:8792"
        )
        self.assertIsNotNone(ADB_TCP_SERIAL_RE.search(sample))
        redacted = redact_text(sample)
        self.assertNotIn(WIFI_ENDPOINT, redacted)
        self.assertNotIn("198.51.100.77:5555", redacted)
        self.assertNotIn(TLS_ENDPOINT, redacted)
        self.assertNotIn("_adb-tls-pairing._tcp", redacted)
        self.assertNotIn("192.0.2.127:41234", redacted)
        self.assertIn("adb connect <serial>", redacted)
        self.assertIn("adb -s <serial>", redacted)
        self.assertIn("http://127.0.0.1:8791", redacted)
        self.assertIn("0.0.0.0:8792", redacted)

    def test_serial_inline_re(self):
        sample = (
            f"cmd: adb -s {FOLD} shell; ANDROID_SERIAL={OTHER}; "
            f"[ro.serialno]: [{FOLD}]; ro.boot.serialno={OTHER}; "
            f"persist.sys.serialno: {FOLD}; adb: device '{OTHER}' not found"
        )
        self.assertIsNotNone(SERIAL_INLINE_RE.search(sample))
        redacted = redact_text(sample)
        self.assertNotIn(FOLD, redacted)
        self.assertNotIn(OTHER, redacted)
        self.assertIn("adb -s <serial> shell", redacted)
        self.assertIn("ANDROID_SERIAL=<serial>", redacted)
        self.assertIn("[ro.serialno]: [<serial>]", redacted)
        self.assertIn("ro.boot.serialno=<serial>", redacted)
        self.assertIn("persist.sys.serialno: <serial>", redacted)
        self.assertIn("adb: device '<serial>' not found", redacted)
        self.assertEqual(redact_text("adb: device offline"), "adb: device offline")

    def test_am_failure_uses_redacted_stdout_or_exit_code_when_stderr_empty(self):
        adb = Adb(serial=FOLD)
        for stdout, expected in ((f"Error: unable to resolve intent on {FOLD}", "unable to resolve intent on <serial>"),
                                 ("", "exit 7")):
            with self.subTest(stdout=stdout), mock.patch.object(
                adb, "_run", return_value=SimpleNamespace(returncode=7, stdout=stdout, stderr="  ")
            ):
                with self.assertRaises(AdbError) as ctx:
                    adb.shell("am", "start")
                self.assertIn(expected, str(ctx.exception))
                self.assertNotIn(FOLD, str(ctx.exception))

    def test_adb_redact_uses_known_serials_and_patterns(self):
        adb = Adb(serial=FOLD)
        adb._known_serials.add(WIFI_ENDPOINT)
        msg = f"primary={FOLD} alt={WIFI_ENDPOINT} other=adb -s {OTHER} url=127.0.0.1:8791"
        out = adb.redact(msg)
        self.assertNotIn(FOLD, out)
        self.assertNotIn(WIFI_ENDPOINT, out)
        self.assertNotIn(OTHER, out)
        self.assertIn("127.0.0.1:8791", out)


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("ANDROID_SERIAL", None)

    def tearDown(self):
        self.env.stop()

    def test_phone_wins_over_emulator(self):
        adb = _adb(DEVICES).resolve()
        self.assertEqual((adb.serial, adb.model, adb.kind), (FOLD, "Pixel 10 Pro Fold", "physical"))
        self.assertEqual(adb.tag, "pixel-10-pro-fold")
        self.assertEqual(adb.transport, "usb")

    def test_emulator_alone_is_not_picked(self):
        only_emulator = "\n".join(l for l in DEVICES.splitlines() if FOLD not in l) + "\n"
        with self.assertRaises(AdbError) as ctx:
            _adb(only_emulator).resolve()
        self.assertIn("emulators are ignored", str(ctx.exception))
        adb = _adb(only_emulator, allow_emulators=True).resolve()
        self.assertEqual((adb.serial, adb.kind), ("emulator-5554", "emulator"))

    def test_two_phones_need_a_choice_and_message_names_models_only(self):
        with self.assertRaises(AdbError) as ctx:
            _adb(TWO_PHONES).resolve()
        message = str(ctx.exception)
        self.assertIn("2 authorized physical devices attached", message)
        self.assertIn("Pixel 9", message)
        self.assertNotIn(FOLD, message)
        self.assertNotIn(OTHER, message)

    def test_model_picks(self):
        adb = _adb(TWO_PHONES, model="pixel 9").resolve()
        self.assertEqual(adb.serial, OTHER)
        self.assertEqual(adb.tag, "pixel-9")
        adb = _adb(TWO_PHONES, model="Pixel_10_Pro_Fold").resolve()
        self.assertEqual(adb.serial, FOLD)
        self.assertEqual(adb.tag, "pixel-10-pro-fold")
        with self.assertRaises(AdbError) as ctx:
            _adb(TWO_PHONES, model="Pixel 8").resolve()
        self.assertIn("Pixel 8", str(ctx.exception))
        self.assertNotIn(OTHER, str(ctx.exception))

    def test_device_codename_and_wireless_preference_resolve(self):
        dual = (
            "List of devices attached\n"
            f"{FOLD}         device usb:0-1.4.2 product:lab-alpha model:Pixel_10_Pro_Fold device:lab-alpha transport_id:4\n"
            f"{WIFI_ENDPOINT} device product:lab-alpha model:Pixel_10_Pro_Fold device:lab-alpha transport_id:5\n"
            f"{OTHER}        device usb:0-1.3 product:lab-beta model:Pixel_10_Pro_XL device:lab-beta transport_id:9\n"
        )

        def fake_run(argv, timeout, binary=False):
            if argv[1:] == ["devices", "-l"]:
                return SimpleNamespace(stdout=dual, stderr="", returncode=0)
            if argv[1:6] == ["-s", WIFI_ENDPOINT, "shell", "getprop", "ro.serialno"]:
                return SimpleNamespace(stdout=FOLD + "\n", stderr="", returncode=0)
            if argv[1:6] == ["-s", FOLD, "shell", "getprop", "ro.serialno"]:
                return SimpleNamespace(stdout=FOLD + "\n", stderr="", returncode=0)
            if argv[1:6] == ["-s", OTHER, "shell", "getprop", "ro.serialno"]:
                return SimpleNamespace(stdout=OTHER + "\n", stderr="", returncode=0)
            return SimpleNamespace(stdout="", stderr="", returncode=0)

        adb = Adb(device="lab-alpha", wireless=True)
        adb._run = fake_run
        adb.resolve()
        self.assertEqual(adb.serial, WIFI_ENDPOINT)
        self.assertEqual(adb.transport, "wireless")
        self.assertEqual(adb.model, "Pixel 10 Pro Fold")
        self.assertEqual(adb.redact(f"usb={FOLD} wifi={WIFI_ENDPOINT}"), "usb=<serial> wifi=<serial>")

    def test_android_serial_env_is_honoured(self):
        os.environ["ANDROID_SERIAL"] = OTHER
        adb = _adb(TWO_PHONES).resolve()
        self.assertEqual(adb.model, "Pixel 9")
        self.assertEqual(adb.tag, "pixel-9")
        self.assertEqual(adb.redact(f"x {OTHER} y"), "x <serial> y")

    def test_explicit_serial_can_pick_an_emulator(self):
        adb = _adb(DEVICES, serial="emulator-5554").resolve()
        self.assertEqual(adb.kind, "emulator")
        self.assertEqual(adb.tag, "sdk-gphone64-arm64")

    def test_missing_requested_serial(self):
        with self.assertRaises(AdbError) as ctx:
            _adb(DEVICES, serial="nope").resolve()
        self.assertNotIn(FOLD, str(ctx.exception))
        self.assertIn("Pixel 10 Pro Fold", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
