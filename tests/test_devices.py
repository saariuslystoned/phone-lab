"""Unit tests for phonelab.devices: deduplication, privacy, alias matching, and wireless helpers."""
from __future__ import annotations

import hashlib
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from phonelab.adb import Adb, AdbError, parse_devices
from phonelab.devices import (
    DeviceRecord,
    connect_wireless,
    deduplicate_devices,
    enable_tcpip,
    match_device,
    pair_wireless,
)

SER_A = "SYNTHSERIALA001"
SER_B = "SYNTHSERIALB002"
WIFI_A = "192.0.2.10:5555"
WIFI_TLS = "adb-SYNTH001-abc._adb-tls-connect._tcp"
PAIR_TARGET = "192.0.2.10:37123"


class DeviceRecordPrivacyTests(unittest.TestCase):
    def test_public_dict_and_repr_never_leak_serials(self):
        rec = DeviceRecord(
            model="Pixel 10 Pro Fold",
            kind="physical",
            transport="usb",
            codename="rango",
            product="rango",
            tag="pixel-10-pro-fold",
            hardware_id="deadbeef",
            transports=("usb", "wireless"),
            serial=SER_A,
            alternate_serials=(WIFI_A,),
        )
        pub = rec.to_public_dict()
        self.assertNotIn("serial", pub)
        self.assertNotIn("alternate_serials", pub)
        self.assertEqual(pub["hardware_id"], "deadbeef")
        self.assertEqual(pub["transports"], ["usb", "wireless"])
        dumped = json.dumps(pub) + repr(rec)
        self.assertNotIn(SER_A, dumped)
        self.assertNotIn(WIFI_A, dumped)


class DeduplicationTests(unittest.TestCase):
    def test_usb_and_wireless_of_same_device_merge_and_prefer_usb_by_default(self):
        text = (
            "List of devices attached\n"
            f"{WIFI_A} device product:rango model:Pixel_10_Pro_Fold device:rango transport_id:5\n"
            f"{SER_A} device usb:0-1.4 product:rango model:Pixel_10_Pro_Fold device:rango transport_id:4\n"
        )
        rows = parse_devices(text)
        prop_calls = []

        def prop_reader(serial: str, prop: str) -> str:
            prop_calls.append((serial, prop))
            return SER_A if prop == "ro.serialno" else ""

        records = deduplicate_devices(rows, prop_reader=prop_reader)
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec.serial, SER_A)
        self.assertEqual(rec.alternate_serials, (WIFI_A,))
        self.assertEqual(rec.transport, "usb")
        self.assertEqual(set(rec.transports), {"usb", "wireless"})
        self.assertEqual(rec.tag, "pixel-10-pro-fold")
        self.assertEqual(rec.hardware_id, hashlib.sha256(SER_A.encode()).hexdigest()[:8])
        self.assertTrue(prop_calls)

        wireless_first = deduplicate_devices(rows, prop_reader=prop_reader, prefer_wireless=True)
        self.assertEqual(wireless_first[0].serial, WIFI_A)
        self.assertEqual(wireless_first[0].transport, "wireless")
        self.assertEqual(wireless_first[0].alternate_serials, (SER_A,))

    def test_wireless_only_uses_wireless_even_without_prefer_wireless(self):
        text = (
            "List of devices attached\n"
            f"{WIFI_TLS} device product:kodiak model:Pixel_Test_Kodiak device:kodiak transport_id:7\n"
        )
        rows = parse_devices(text)
        called = []

        def prop_reader(serial: str, prop: str) -> str:
            called.append((serial, prop))
            return SER_A

        records = deduplicate_devices(rows, prop_reader=prop_reader, prefer_wireless=False)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].transport, "wireless")
        self.assertEqual(records[0].serial, WIFI_TLS)
        self.assertEqual(called, [])

    def test_usb_only_does_not_probe_getprop(self):
        text = (
            "List of devices attached\n"
            f"{SER_A} device usb:0-1.4 product:rango model:Pixel_10_Pro_Fold device:rango transport_id:4\n"
            f"{SER_B} device usb:0-1.5 product:mustang model:Pixel_10_Pro_XL device:mustang transport_id:5\n"
        )
        rows = parse_devices(text)
        called = []

        def prop_reader(serial: str, prop: str) -> str:
            called.append((serial, prop))
            return ""

        records = deduplicate_devices(rows, prop_reader=prop_reader)
        self.assertEqual(len(records), 2)
        self.assertEqual(called, [])

    def test_duplicate_model_tags_are_disambiguated(self):
        text = (
            "List of devices attached\n"
            f"{SER_A} device usb:0-1.4 product:rango model:Pixel_10_Pro_Fold device:rango transport_id:4\n"
            f"{SER_B} device usb:0-1.5 product:rango model:Pixel_10_Pro_Fold device:rango transport_id:5\n"
        )
        records = deduplicate_devices(parse_devices(text))
        self.assertEqual(len(records), 2)
        self.assertNotEqual(records[0].tag, records[1].tag)
        self.assertTrue(records[0].tag.startswith("pixel-10-pro-fold-"))
        self.assertTrue(records[1].tag.startswith("pixel-10-pro-fold-"))
        self.assertNotEqual(records[0].lock_key, records[1].lock_key)
        self.assertTrue(records[0].lock_key.startswith("rango-"))
        self.assertTrue(records[1].lock_key.startswith("rango-"))


class MatchDeviceTests(unittest.TestCase):
    def test_match_friendly_aliases_and_ro_product_device_fallback(self):
        records = [
            DeviceRecord(model="Pixel 10 Pro Fold", kind="physical", transport="usb",
                         codename="rango", product="rango", tag="pixel-10-pro-fold",
                         hardware_id="11111111", serial=SER_A),
            DeviceRecord(model="Pixel 10 Pro XL", kind="physical", transport="usb",
                         codename="mustang", product="mustang", tag="pixel-10-pro-xl",
                         hardware_id="22222222", serial=SER_B),
            DeviceRecord(model="Test Phone K", kind="physical", transport="usb",
                         codename="", product="", tag="test-phone-k",
                         hardware_id="33333333", serial="SYNTHSERK003"),
            DeviceRecord(model="Test Phone Y", kind="physical", transport="usb",
                         codename="yogi", product="yogi", tag="test-phone-y",
                         hardware_id="44444444", serial="SYNTHSERY004"),
        ]

        self.assertEqual([r.serial for r in match_device(records, "rango")], [SER_A])
        self.assertEqual([r.serial for r in match_device(records, "MUSTANG")], [SER_B])
        self.assertEqual([r.serial for r in match_device(records, "yogi")], ["SYNTHSERY004"])
        self.assertEqual([r.serial for r in match_device(records, "pixel-10-pro-xl")], [SER_B])

        def fake_prop(serial: str, prop: str) -> str:
            if serial == "SYNTHSERK003" and prop == "ro.product.device":
                return "kodiak"
            return ""

        kodiak_hits = match_device(records, "kodiak", prop_reader=fake_prop)
        self.assertEqual([r.serial for r in kodiak_hits], ["SYNTHSERK003"])


class WirelessHelpersTests(unittest.TestCase):
    def test_enable_tcpip_success_and_error_redaction(self):
        adb = Adb(serial=SER_A)
        adb.tag = "pixel-10-pro-fold"
        adb._run = lambda argv, timeout, binary=False: SimpleNamespace(
            stdout="restarting in TCP mode port: 5555\n", stderr="", returncode=0
        )
        res = enable_tcpip(adb, port=5555)
        self.assertTrue(res["ok"])
        self.assertEqual(res["port"], 5555)

        adb._run = lambda argv, timeout, binary=False: SimpleNamespace(
            stdout="", stderr=f"error: device '{SER_A}' not found", returncode=1
        )
        with self.assertRaises(AdbError) as ctx:
            enable_tcpip(adb, port=5555)
        self.assertNotIn(SER_A, str(ctx.exception))
        self.assertIn("<serial>", str(ctx.exception))

    def test_connect_wireless_redacts_endpoint_on_success_and_failure(self):
        with mock.patch("phonelab.devices.subprocess.run") as run_mock:
            run_mock.return_value = SimpleNamespace(
                stdout=f"connected to {WIFI_A}\n", stderr="", returncode=0
            )
            res = connect_wireless(WIFI_A)
        self.assertTrue(res["ok"])
        self.assertNotIn(WIFI_A, json.dumps(res))
        self.assertIn("<serial>", res["message"])

        with mock.patch("phonelab.devices.subprocess.run") as run_mock:
            run_mock.return_value = SimpleNamespace(
                stdout="unable to connect to host 192.0.2.10 (Connection refused)\n", stderr="", returncode=0
            )
            with self.assertRaises(AdbError) as ctx:
                connect_wireless(WIFI_A)
        self.assertNotIn(WIFI_A, str(ctx.exception))
        self.assertNotIn("192.0.2.10", str(ctx.exception))
        self.assertIn("<serial>", str(ctx.exception))

    def test_pair_wireless_redacts_target_and_code(self):
        code = "482910"
        with mock.patch("phonelab.devices.subprocess.run") as run_mock:
            run_mock.return_value = SimpleNamespace(
                stdout=f"Successfully paired to {PAIR_TARGET} [guid={WIFI_TLS}]\n",
                stderr="",
                returncode=0,
            )
            res = pair_wireless(PAIR_TARGET, code)
        self.assertTrue(res["ok"])
        dumped = json.dumps(res)
        self.assertNotIn(PAIR_TARGET, dumped)
        self.assertNotIn(WIFI_TLS, dumped)
        self.assertNotIn(code, dumped)

        with mock.patch("phonelab.devices.subprocess.run") as run_mock:
            run_mock.return_value = SimpleNamespace(
                stdout="", stderr=f"Failed: wrong code {code} for {PAIR_TARGET}", returncode=1
            )
            with self.assertRaises(AdbError) as ctx:
                pair_wireless(PAIR_TARGET, code)
        self.assertNotIn(PAIR_TARGET, str(ctx.exception))
        self.assertNotIn(code, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
