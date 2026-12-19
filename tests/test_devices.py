"""Unit tests for phonelab.devices: deduplication, privacy, alias matching, and wireless helpers."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from phonelab.adb import Adb, AdbError, parse_devices
from phonelab.devices import (
    DeviceRecord,
    connect_wireless,
    deduplicate_devices,
    enable_tcpip,
    list_devices,
    list_fastboot_devices,
    load_pool_config,
    match_device,
    pair_wireless,
    parse_fastboot_devices,
    resolve_pool_lock_key,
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
            codename="lab-alpha",
            product="lab-alpha",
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
            f"{WIFI_A} device product:lab-alpha model:Pixel_10_Pro_Fold device:lab-alpha transport_id:5\n"
            f"{SER_A} device usb:0-1.4 product:lab-alpha model:Pixel_10_Pro_Fold device:lab-alpha transport_id:4\n"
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
            f"{WIFI_TLS} device product:lab-linux model:Pixel_Test_Linux device:lab-linux transport_id:7\n"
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
            f"{SER_A} device usb:0-1.4 product:lab-alpha model:Pixel_10_Pro_Fold device:lab-alpha transport_id:4\n"
            f"{SER_B} device usb:0-1.5 product:lab-beta model:Pixel_10_Pro_XL device:lab-beta transport_id:5\n"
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
            f"{SER_A} device usb:0-1.4 product:lab-alpha model:Pixel_10_Pro_Fold device:lab-alpha transport_id:4\n"
            f"{SER_B} device usb:0-1.5 product:lab-alpha model:Pixel_10_Pro_Fold device:lab-alpha transport_id:5\n"
        )
        records = deduplicate_devices(parse_devices(text))
        self.assertEqual(len(records), 2)
        self.assertNotEqual(records[0].tag, records[1].tag)
        self.assertTrue(records[0].tag.startswith("pixel-10-pro-fold-"))
        self.assertTrue(records[1].tag.startswith("pixel-10-pro-fold-"))
        self.assertNotEqual(records[0].lock_key, records[1].lock_key)
        self.assertTrue(records[0].lock_key.startswith("lab-alpha-"))
        self.assertTrue(records[1].lock_key.startswith("lab-alpha-"))


class MatchDeviceTests(unittest.TestCase):
    def test_match_friendly_aliases_and_ro_product_device_fallback(self):
        records = [
            DeviceRecord(model="Pixel 10 Pro Fold", kind="physical", transport="usb",
                         codename="lab-alpha", product="lab-alpha", tag="pixel-10-pro-fold",
                         hardware_id="11111111", serial=SER_A),
            DeviceRecord(model="Pixel 10 Pro XL", kind="physical", transport="usb",
                         codename="lab-beta", product="lab-beta", tag="pixel-10-pro-xl",
                         hardware_id="22222222", serial=SER_B),
            DeviceRecord(model="Test Phone K", kind="physical", transport="usb",
                         codename="", product="", tag="test-phone-k",
                         hardware_id="33333333", serial="SYNTHSERK003"),
            DeviceRecord(model="Test Phone Y", kind="physical", transport="usb",
                         codename="lab-gamma", product="lab-gamma", tag="test-phone-y",
                         hardware_id="44444444", serial="SYNTHSERY004"),
        ]

        self.assertEqual([r.serial for r in match_device(records, "lab-alpha")], [SER_A])
        self.assertEqual([r.serial for r in match_device(records, "LAB-BETA")], [SER_B])
        self.assertEqual([r.serial for r in match_device(records, "lab-gamma")], ["SYNTHSERY004"])
        self.assertEqual([r.serial for r in match_device(records, "pixel-10-pro-xl")], [SER_B])

        def fake_prop(serial: str, prop: str) -> str:
            if serial == "SYNTHSERK003" and prop == "ro.product.device":
                return "lab-linux"
            return ""

        linux_hits = match_device(records, "lab-linux", prop_reader=fake_prop)
        self.assertEqual([r.serial for r in linux_hits], ["SYNTHSERK003"])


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


class PoolAndFastbootTests(unittest.TestCase):
    def test_parse_and_list_fastboot_devices_never_leak_serial(self):
        fb_out = "SYNTHFB001\tfastboot\n\nignored line\nSYNTHFB002 recovery\n"
        rows = parse_fastboot_devices(fb_out)
        self.assertEqual(rows, [{"serial": "SYNTHFB001", "state": "fastboot"}])

        def fake_run(argv, capture_output, text, timeout):
            if argv[1:] == ["devices"]:
                return SimpleNamespace(stdout=fb_out, stderr="", returncode=0)
            if "getvar" in argv:
                return SimpleNamespace(stdout="", stderr="(bootloader) product:fold-synth\n", returncode=0)
            return SimpleNamespace(stdout="", stderr="", returncode=1)

        with mock.patch("phonelab.devices.subprocess.run", side_effect=fake_run):
            recs = list_fastboot_devices(host="workstation-a")
        self.assertEqual(len(recs), 1)
        pub = recs[0].to_public_dict()
        self.assertEqual(pub["mode"], "fastboot")
        self.assertEqual(pub["codename"], "fold-synth")
        self.assertEqual(pub["lock_key"], "fold-synth")
        self.assertEqual(pub["host"], "workstation-a")
        self.assertTrue(pub["online"])
        self.assertNotIn("SYNTHFB001", json.dumps(pub) + repr(recs[0]))

    def test_load_pool_config_validation_and_symlink_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "pool.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "host": "workstation-a",
                        "devices": [
                            {
                                "alias": "phone-linux",
                                "model": "Synth Linux Phone",
                                "codename": "phone-linux",
                                "mode": "ssh",
                                "ssh_target": "root@192.0.2.55",
                                "ssh_strict_host_key_checking": False,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_pool_config(cfg_path)
            self.assertEqual(cfg.host, "workstation-a")
            self.assertEqual(len(cfg.devices), 1)
            self.assertFalse(cfg.devices[0].ssh_strict_host_key_checking)
            self.assertNotIn("192.0.2.55", repr(cfg.devices[0]))

            link = root / "link.json"
            link.symlink_to(cfg_path)
            with self.assertRaises(AdbError):
                load_pool_config(link)

            bad_cfg = root / "bad.json"
            bad_cfg.write_text(
                json.dumps({"devices": [{"alias": "bad", "mode": "ssh", "ssh_target": "-oProxyCommand=id"}]}),
                encoding="utf-8",
            )
            with self.assertRaises(AdbError):
                load_pool_config(bad_cfg)

    def test_list_devices_merges_adb_fastboot_and_ssh_without_leaking_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "pool.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "host": "workstation-a",
                        "devices": [
                            {
                                "alias": "phone-linux",
                                "model": "Synth XL",
                                "codename": "phone-linux",
                                "mode": "ssh",
                                "ssh_target": "root@192.0.2.42",
                            },
                            {
                                "alias": "phone-adb",
                                "model": "Synth ADB",
                                "codename": "phone-adb",
                                "mode": "ssh",
                                "ssh_target": "root@192.0.2.43",
                            },
                            {
                                "alias": "phone-fb",
                                "model": "Synth Fold",
                                "codename": "phone-fb",
                                "mode": "fastboot",
                                "serial": "SYNTHFB009",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )

            adb_stdout = (
                "List of devices attached\n"
                "SYNTHADB001 device usb:0-1 product:phone-adb model:Synth_ADB device:phone-adb transport_id:1\n"
            )

            def fake_run(argv, capture_output, text, timeout):
                if argv[0] == "fastboot" and argv[1:] == ["devices"]:
                    return SimpleNamespace(stdout="SYNTHFB009\tfastboot\n", stderr="", returncode=0)
                if argv[0] == "fastboot" and "getvar" in argv:
                    return SimpleNamespace(stdout="", stderr="product: phone-fb\n", returncode=0)
                if argv[0] == "ssh":
                    return SimpleNamespace(stdout="", stderr="", returncode=0)
                return SimpleNamespace(stdout="", stderr="", returncode=1)

            with mock.patch("phonelab.devices.Adb._run", return_value=SimpleNamespace(stdout=adb_stdout, stderr="", returncode=0)), \
                 mock.patch("phonelab.devices.subprocess.run", side_effect=fake_run):
                recs = list_devices(
                    include_fastboot=True,
                    include_pool=True,
                    pool_config=cfg_path,
                )

            by_key = {r.lock_key: r for r in recs}
            self.assertEqual(set(by_key), {"phone-adb", "phone-fb", "phone-linux"})
            self.assertEqual(by_key["phone-adb"].mode, "adb")
            self.assertEqual(by_key["phone-adb"].transports, ("usb",))
            self.assertEqual(by_key["phone-fb"].mode, "fastboot")
            self.assertEqual(by_key["phone-fb"].model, "Synth Fold")
            self.assertEqual(by_key["phone-linux"].mode, "ssh")
            self.assertTrue(by_key["phone-linux"].online)
            self.assertEqual(by_key["phone-linux"].host, "workstation-a")

            dumped = json.dumps([r.to_public_dict() for r in recs])
            for secret in ("SYNTHADB001", "SYNTHFB009", "192.0.2.42", "192.0.2.43"):
                self.assertNotIn(secret, dumped)

            self.assertEqual(resolve_pool_lock_key("phone-linux", pool_config=cfg_path), "phone-linux")
            self.assertEqual(resolve_pool_lock_key("Synth Fold", pool_config=cfg_path), "phone-fb")


if __name__ == "__main__":
    unittest.main()
