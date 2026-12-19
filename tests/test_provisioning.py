"""Offline only: every tool call is mocked, every boot image and key synthetic."""
from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import struct
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from phonelab.__main__ import main
from phonelab.adb import AdbError
from phonelab.devices import assert_lab_device, load_pool_config


class OfflineCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.run = self.enterContext(patch("subprocess.run"))
        self.run.return_value = subprocess.CompletedProcess([], 0, "", "")
        self.popen = self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("unexpected tool")))

    def cli(self, command, *args, ok=True):
        out = io.StringIO()
        with redirect_stdout(out):
            code = main([command, "--json", *map(str, args)])
        self.assertEqual(code == 0, ok, out.getvalue())
        receipt = json.loads(out.getvalue())
        self.assertEqual(receipt["ok"], ok)
        self.assertNotIn("SYNTH", out.getvalue())
        self.assertNotIn(str(self.root), out.getvalue())
        return receipt

    def tearDown(self):
        self.popen.assert_not_called()


class LabTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.pool = self.root / "pool.json"
        self.entries = [
            {"alias": "lab-alpha", "role": "lab", "os_role": "android", "preferred_slot": "a",
             "adb_serial": "SYNTH-ADB", "fastboot_serial": "SYNTH-FB"},
            {"alias": "personal-handset", "serial": "SYNTH-P", "role": "personal"},
            {"alias": "legacy", "serial": "SYNTH-OLD"},
            {"alias": "lab-linux", "serial": "SYNTH-LAB", "role": "lab", "os_role": "linux"},
        ]
        self.write_pool()

    def write_pool(self):
        self.pool.write_text(json.dumps({"devices": self.entries}))

    def lab(self, command, serial, *args, ok=True):
        selector = ["--serial", serial] if serial else []
        return self.cli(command, "--pool-config", self.pool, *selector, *args, ok=ok)

    def test_policy(self):
        cfg = load_pool_config(self.pool)
        self.assertEqual(cfg.devices[2].role, "personal")
        self.assertNotIn("SYNTH", repr(cfg))
        for serial in ("SYNTH-ADB", "SYNTH-FB"):
            self.assertIs(assert_lab_device(serial, cfg), cfg.devices[0])
        self.assertEqual(assert_lab_device("SYNTH-LAB", self.pool).os_role, "linux")
        for name, invalid in (("role", "Lab"), ("os_role", "other"), ("preferred_slot", "c"),
                              ("adb_serial", 12), ("fastboot_serial", [])):
            with self.subTest(name=name):
                self.entries[0] = {"alias": "bad", name: invalid}
                self.write_pool()
                with self.assertRaisesRegex(AdbError, name):
                    load_pool_config(self.pool)
        self.run.assert_not_called()

    def test_isolation_even_with_environment_and_overrides(self):
        with patch.dict(os.environ, {"ANDROID_SERIAL": "SYNTH-LAB"}):
            for serial in (None, "SYNTH-P", "SYNTH-OLD", "SYNTH-UNKNOWN", "lab-alpha"):
                self.lab("fastboot", serial, "--allow-lab-userdata-wipe", "--allow-role-override", "-w", ok=False)
                self.lab("provision-android", serial, ok=False)
        self.lab("fastboot", "SYNTH-ADB", "reboot", ok=False)
        self.lab("provision-android", "SYNTH-FB", ok=False)
        self.entries.append({"alias": "duplicate", "serial": "SYNTH-FB"})
        self.write_pool()
        self.lab("fastboot", "SYNTH-FB", "reboot", ok=False)
        self.run.assert_not_called()

    def test_wipe_and_slot_guards(self):
        for operation in ("-w", "erase userdata", "format userdata", "erase metadata", "format metadata",
                          "flash userdata image.img", "--set-active=b", "set_active b"):
            with self.subTest(operation=operation):
                self.run.reset_mock()
                words = operation.split()
                flag = "--allow-role-override" if "active" in operation else "--allow-lab-userdata-wipe"
                denied = self.lab("fastboot", "SYNTH-FB", *words, ok=False)
                self.assertIn(flag, denied["error"])
                self.lab("fastboot", "SYNTH-FB", "--", *words, ok=False)
                self.run.assert_not_called()
                self.lab("fastboot", "SYNTH-FB", flag, "--", *words)
                self.assertEqual(self.run.call_count, 1)
                self.assertEqual(self.run.call_args.args[0], ["fastboot", "-s", "SYNTH-FB", *words])
        self.lab("fastboot", "SYNTH-FB", "--set-active=a")
        self.lab("fastboot", "SYNTH-LAB", "reboot")

    def test_fastboot_receipt_filters_output_and_failures(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, "", "current-slot: a\nSYNTH-FB")
        receipt = self.lab("fastboot", "SYNTH-FB", "getvar", "current-slot")
        self.assertEqual(receipt["slot"], "a")
        self.run.return_value = subprocess.CompletedProcess([], 1, "", "SYNTH-FB")
        self.lab("fastboot", "SYNTH-FB", "reboot", ok=False)

    def test_no_selector_injection_or_unchecked_options(self):
        for words in ("-s SYNTH-P reboot", "--serial=SYNTH-P reboot", "-wsSYNTH-P", "--set-active=other",
                      "getvar product -w", "flash boot -w", "format:ext4 metadata", "erase userdata_a"):
            self.lab("fastboot", "SYNTH-FB", "--", *words.split(), ok=False)
        self.run.assert_not_called()

    def test_dry_runs_are_offline(self):
        self.lab("fastboot", "SYNTH-FB", "--dry-run", "getvar", "product")
        self.lab("fastboot", "SYNTH-FB", "--dry-run", "-w", ok=False)
        self.lab("provision-android", "SYNTH-ADB", "--dry-run")
        self.run.assert_not_called()

    def test_authentication_and_secure_property_gate_every_write(self):
        for outputs in (("unauthorized",), ("offline",), ("device", "0"), ("device", "")):
            self.run.reset_mock()
            self.run.side_effect = [subprocess.CompletedProcess([], 0, text, "") for text in outputs]
            self.lab("provision-android", "SYNTH-ADB", ok=False)
            self.assertEqual(self.run.call_count, len(outputs))
        self.run.side_effect = subprocess.TimeoutExpired(["adb", "-s", "SYNTH-ADB"], 20)
        self.lab("provision-android", "SYNTH-ADB", ok=False)

    def test_repeatable_exact_setup_and_optional_wizard(self):
        commands = ["get-state", "shell getprop ro.adb.secure", "shell settings put global device_provisioned 1",
                    "shell settings put secure user_setup_complete 1", "shell settings put global adb_allowed_connection_time 0",
                    "shell settings put global stay_on_while_plugged_in 3",
                    "shell pm disable-user --user 0 com.google.android.setupwizard", "shell input keyevent KEYCODE_HOME"]
        expected = [["adb", "-s", "SYNTH-ADB", *word.split()] for word in commands]
        for fail in (None, 6, 2):
            self.run.reset_mock()
            self.run.side_effect = [subprocess.CompletedProcess([], int(i == fail), out, "SYNTH-ADB")
                                    for i, out in enumerate(["device\n", "1\n"] + [""] * 6)]
            receipt = self.lab("provision-android", "SYNTH-ADB", ok=fail != 2)
            self.assertEqual([call.args[0] for call in self.run.call_args_list],
                             expected[:3] if fail == 2 else expected)
            self.assertEqual("warning" in receipt, fail == 6)


def boot_image(ramdisk, version=4, kernel=b""):
    header = bytearray(4096)
    struct.pack_into("<8s4I", header, 0, b"ANDROID!", len(kernel), len(ramdisk), 0, 1584)
    struct.pack_into("<I", header, 40, version)
    return header + kernel + bytes(-len(kernel) % 4096) + ramdisk + bytes(-len(ramdisk) % 4096)


def read_newc(data):
    files = {}
    pos = 0
    while True:
        if data[pos:pos + 6] != b"070701":
            raise AssertionError("invalid newc magic")
        size = int(data[pos + 54:pos + 62], 16)
        namesize = int(data[pos + 94:pos + 102], 16)
        pos += 110
        name = data[pos:pos + namesize - 1].decode()
        pos = (pos + namesize + 3) & ~3
        if name == "TRAILER!!!":
            return files
        files[name] = data[pos:pos + size]
        pos = (pos + size + 3) & ~3


class ImageTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.src, self.dest, self.key = (self.root / name for name in ("init_boot.img", "patched.img", "lab.pub"))
        self.blob = struct.pack("<II", 64, 1) + b"\xff" * 256 + bytes(256) + struct.pack("<I", 65537)
        self.encoded = base64.b64encode(self.blob)
        self.key.write_bytes(self.encoded + b" lab-alpha\n" + self.encoded + b" another-comment\n")
        # Empty newc archive (a single trailer, padded to four bytes).
        self.cpio = b"070701" + b"00000000" * 11 + b"0000000b00000000TRAILER!!!" + bytes(4)
        self.original = gzip.compress(self.cpio, mtime=0)
        self.src.write_bytes(boot_image(self.original, kernel=b"kernel"))

    def image(self, *args, ok=True):
        return self.cli("patch-init-boot", "--input", self.src, "--output", self.dest,
                        "--adb-pubkey", self.key, *args, ok=ok)

    def tearDown(self):
        self.run.assert_not_called()
        super().tearDown()

    def test_v4_layout_receipts_and_hook(self):
        before = self.src.read_bytes()
        info = self.cli("patch-init-boot", "--inspect", "--input", self.src)
        self.assertEqual(info["ramdisk_size"], len(self.original))
        plan = self.image("--dry-run")
        self.assertFalse(self.dest.exists())
        result = self.image()
        after = self.dest.read_bytes()
        self.assertEqual(self.src.read_bytes(), before)
        self.assertEqual(after[:12], before[:12])
        self.assertEqual(after[16:8192 + len(self.original)], before[16:8192 + len(self.original)])
        self.assertEqual(struct.unpack_from("<I", after, 40)[0], 4)
        size, = struct.unpack_from("<I", after, 12)
        self.assertGreater(size, len(self.original))
        self.assertEqual(size, result["patched_ramdisk_size"])
        self.assertEqual(len(after) % 4096, 0)
        self.assertFalse(any(after[8192 + size:]))
        self.assertEqual(result["input_sha256"], hashlib.sha256(before).hexdigest())
        self.assertEqual(result["output_sha256"], hashlib.sha256(after).hexdigest())
        self.assertEqual(plan["output_sha256"], result["output_sha256"])
        self.assertEqual(result["key_count"], 1)
        self.assertEqual(result["key_fingerprints_sha256"], [hashlib.sha256(self.blob).hexdigest()])
        raw = gzip.decompress(after[8192:8192 + size])
        self.assertTrue(raw.startswith(self.cpio))
        files = read_newc(raw[len(self.cpio):])
        self.assertEqual(files["overlay.d/sbin/phonelab_adb_keys"], self.encoded + b"\n")
        rc = files["overlay.d/init.phonelab_adb.rc"]
        self.assertIn(b"on post-fs-data", rc)
        self.assertIn(b"exec -- /system/bin/sh", rc)
        script = files["overlay.d/sbin/phonelab_seed_adb.sh"]
        for text in (b"02750", b"0640", b"system:shell", b"/data/misc/adb/adb_keys",
                     b"/system/bin/restorecon -RF /data/misc/adb", b"persist.sys.usb.config mtp,adb"):
            self.assertIn(text, script)
        self.assertNotIn(b"ro.adb.secure", raw)
        self.image(ok=False)  # never overwrite an existing file

    def test_multi_key_and_invalid_keys(self):
        second = self.root / "second.pub"
        ed = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(range(32))
        second.write_bytes(b"ssh-ed25519 " + base64.b64encode(ed))
        self.assertEqual(self.image("--adb-pubkey", second, "--dry-run")["key_count"], 2)
        for bad in (b"", b"  \n", b"-----BEGIN PRIVATE KEY-----", b"not-base64", b"YWJj", b"ssh-ed25519"):
            second.write_bytes(bad)
            self.image("--adb-pubkey", second, ok=False)
        self.assertFalse(self.dest.exists())

    def test_reject_invalid_or_signed_images(self):
        v4 = boot_image(self.original)
        signed = bytearray(v4) + bytes(4096)
        struct.pack_into("<I", signed, 1580, 4096)
        for bad in (b"short", b"bad" + v4[3:], boot_image(self.original, 3), v4[:4097],
                    boot_image(b"unsupported"), signed, v4 + b"AVBf"):
            self.src.write_bytes(bad)
            self.image(ok=False)
        self.assertFalse(self.dest.exists())

    def test_lz4_blocks_preserve_original(self):
        legacy = b"\x02\x21\x4c\x18" + struct.pack("<I", 5) + b"\x40test"
        frame = b"\x04\x22\x4d\x18\x60\x40\x82" + struct.pack("<I", 0x80000004) + b"test" + bytes(4)
        for codec, original in (("lz4-legacy", legacy), ("lz4-frame", frame)):
            self.src.write_bytes(boot_image(original))
            self.dest = self.root / codec
            receipt = self.image()
            self.assertEqual(receipt["codec"], codec)
            ramdisk = self.dest.read_bytes()[4096:4096 + receipt["patched_ramdisk_size"]]
            self.assertTrue(ramdisk.startswith(original))
            extra = ramdisk[len(original):]
            if codec == "lz4-legacy":
                self.assertEqual(struct.unpack_from("<I", extra)[0], len(extra) - 4)
                self.assertEqual(extra[4], 0xf0)
                offset = 5
                while extra[offset] == 255:
                    offset += 1
                self.assertEqual(15 + sum(extra[5:offset + 1]), len(extra) - offset - 1)
                archive = extra[offset + 1:]
            else:
                self.assertEqual(extra[:7], frame[:7])
                self.assertEqual(struct.unpack_from("<I", extra, 7)[0], (len(extra) - 15) | 0x80000000)
                archive = extra[11:-4]
            self.assertIn("overlay.d/init.phonelab_adb.rc", read_newc(archive))
