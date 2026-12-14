"""Unit tests for phonelab.lock: cooperative locks, quarantine, symlinks, and busy-process guards."""
from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from phonelab.lock import (
    DEFAULT_BUSY_PROCESSES,
    LOCK_SCHEMA,
    LockError,
    acquire_lock,
    check_busy_processes,
    device_guard,
    device_lock_key,
    lock_status,
    release_lock,
    renew_lock,
    resolve_lock_dir,
)


class _FakeAdb:
    def __init__(self, tag="pixel-10-pro-fold", model="Pixel 10 Pro Fold", ps_out="", device_codename="", lock_key=""):
        self.tag = tag
        self.model = model
        self.device_codename = device_codename
        self.lock_key = lock_key
        self.serial = "SYNTHSERIAL123"
        self.hardware_id = "abcd1234"
        self.ps_out = ps_out

    def shell(self, *args, timeout=15):
        if args[:2] == ("ps", "-A"):
            return self.ps_out
        return ""


class LockDirPrecedenceTests(unittest.TestCase):
    def test_lock_dir_resolution_order(self):
        with mock.patch.dict(
            os.environ,
            {
                "PHONELAB_LOCK_DIR": "/tmp/phonelab-locks-env",
                "SMOKY_DEVICE_LOCK_DIR": "/tmp/smoky-locks-env",
            },
            clear=False,
        ):
            self.assertEqual(resolve_lock_dir("/tmp/explicit-locks"), Path("/tmp/explicit-locks"))
            self.assertEqual(resolve_lock_dir(), Path("/tmp/phonelab-locks-env"))
            os.environ.pop("PHONELAB_LOCK_DIR")
            self.assertEqual(resolve_lock_dir(), Path("/tmp/smoky-locks-env"))
            os.environ.pop("SMOKY_DEVICE_LOCK_DIR")
            self.assertEqual(
                resolve_lock_dir(),
                Path.home() / ".local" / "state" / "smoky" / "device-locks",
            )


class LockLifecycleTests(unittest.TestCase):
    def test_acquire_renew_status_release_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            payload = acquire_lock("pixel-10-pro-fold", owner="agent-a", ttl_s=60, lock_dir=lock_dir)
            self.assertEqual(payload["schema"], LOCK_SCHEMA)
            self.assertEqual(payload["owner"], "agent-a")
            self.assertEqual(payload["ttl_minutes"], 1)
            self.assertRegex(payload["lease_id"], r"^[0-9a-f]{16}$")
            self.assertIsNone(payload["note"])
            self.assertIsNone(payload["iface"])
            self.assertIsNone(payload["adb_serial"])
            self.assertTrue(payload["acquired_at"].endswith("Z"))
            self.assertTrue(payload["expires_at"].endswith("Z"))

            dir_mode = stat.S_IMODE(lock_dir.stat().st_mode)
            file_mode = stat.S_IMODE((lock_dir / "pixel-10-pro-fold.json").stat().st_mode)
            self.assertEqual(dir_mode, 0o700)
            self.assertEqual(file_mode, 0o600)

            st = lock_status("pixel-10-pro-fold", lock_dir=lock_dir)
            self.assertTrue(st["locked"])
            self.assertFalse(st["quarantined"])
            self.assertEqual(st["lock"]["owner"], "agent-a")

            with self.assertRaises(LockError) as ctx:
                acquire_lock("pixel-10-pro-fold", owner="agent-b", ttl_s=60, lock_dir=lock_dir)
            self.assertEqual(ctx.exception.exit_code, 4)

            renewed = renew_lock("pixel-10-pro-fold", owner="agent-a", ttl_s=120, lock_dir=lock_dir)
            self.assertGreater(renewed["expires_at_epoch"], payload["expires_at_epoch"])

            with self.assertRaises(LockError):
                release_lock("pixel-10-pro-fold", owner="agent-b", lock_dir=lock_dir)

            rel = release_lock("pixel-10-pro-fold", owner="agent-a", lock_dir=lock_dir)
            self.assertTrue(rel["released"])
            self.assertFalse(lock_status("pixel-10-pro-fold", lock_dir=lock_dir)["locked"])

    def test_accepts_phonelab_schema_and_detects_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lock_dir.mkdir(mode=0o700)
            meta = lock_dir / "pixel-9.json"
            meta.write_text(
                json.dumps(
                    {
                        "schema": "phone-lab.device-lock.v1",
                        "device": "pixel-9",
                        "owner": "legacy-owner",
                        "expires_at_epoch": time.time() + 100,
                    }
                )
            )
            st = lock_status("pixel-9", lock_dir=lock_dir)
            self.assertTrue(st["locked"])
            with self.assertRaises(LockError):
                acquire_lock("pixel-9", owner="other", lock_dir=lock_dir)

            meta.write_text(
                json.dumps(
                    {
                        "schema": "smoky.device-lock.v1",
                        "device": "pixel-9",
                        "owner": "legacy-owner",
                        "acquired_at_epoch": time.time() - 120,
                        "ttl_minutes": 1,
                    }
                )
            )
            st_exp = lock_status("pixel-9", lock_dir=lock_dir)
            self.assertFalse(st_exp["locked"])
            self.assertTrue(st_exp["expired"])

            meta.write_text(
                json.dumps(
                    {
                        "schema": "phone-lab.device-lock.v1",
                        "device": "pixel-9",
                        "owner": "legacy-owner",
                        "expires_at_epoch": time.time() - 10,
                    }
                )
            )
            st_exp2 = lock_status("pixel-9", lock_dir=lock_dir)
            self.assertFalse(st_exp2["locked"])
            self.assertTrue(st_exp2["expired"])
            acquired = acquire_lock("pixel-9", owner="other", lock_dir=lock_dir)
            self.assertEqual(acquired["schema"], "smoky.device-lock.v1")

    def test_lock_status_redacts_adb_serial_and_inline_serials(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lock_dir.mkdir(mode=0o700)
            secret = "SYNTHSECRET999"
            (lock_dir / "kodiak.json").write_text(
                json.dumps(
                    {
                        "schema": "smoky.device-lock.v1",
                        "device": "kodiak",
                        "owner": "bench-owner",
                        "adb_serial": secret,
                        "command": f"adb -s {secret} shell test",
                        "expires_at_epoch": time.time() + 120,
                    }
                )
            )
            (lock_dir / "quarantine-kodiak.json").write_text(
                json.dumps({"reason": f"thermal fault on {secret}", "serial": secret})
            )
            st = lock_status("kodiak", lock_dir=lock_dir)
            dumped = json.dumps(st)
            self.assertNotIn(secret, dumped)
            self.assertEqual(st["lock"]["adb_serial"], "<serial>")
            self.assertEqual(st["quarantine"]["serial"], "<serial>")

    def test_symlink_lock_dir_and_files_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_dir = Path(tmp) / "real"
            real_dir.mkdir()
            sym_dir = Path(tmp) / "sym-locks"
            sym_dir.symlink_to(real_dir)
            with self.assertRaises(LockError) as ctx:
                acquire_lock("pixel-9", owner="a", lock_dir=sym_dir)
            self.assertEqual(ctx.exception.reason, "symlink")

            target = Path(tmp) / "target.json"
            target.write_text("{}")
            (real_dir / "pixel-9.json").symlink_to(target)
            with self.assertRaises(LockError) as ctx:
                lock_status("pixel-9", lock_dir=real_dir)
            self.assertEqual(ctx.exception.reason, "symlink")


class GuardAndBusyTests(unittest.TestCase):
    def test_device_lock_key_prefers_codename_and_never_uses_serial(self):
        adb_fallback = _FakeAdb()
        key = device_lock_key(adb_fallback)
        self.assertEqual(key, "pixel-10-pro-fold")
        self.assertNotIn(adb_fallback.serial, key)

        adb_codename = _FakeAdb(device_codename="kodiak")
        self.assertEqual(device_lock_key(adb_codename), "kodiak")

        adb_collision = _FakeAdb(device_codename="rango", lock_key="rango-deadbe")
        self.assertEqual(device_lock_key(adb_collision), "rango-deadbe")

    def test_check_busy_processes(self):
        ps_out = (
            "USER PID PPID VSZ RSS WCHAN ADDR S NAME\n"
            "u0_a10 100 1 1000 500 0 0 S com.android.systemui\n"
            "shell 200 10 1000 500 0 0 R llama-bench\n"
            "u0_a20 300 1 1000 500 0 0 S org.dolphinemu.dolphinemu\n"
        )
        adb = _FakeAdb(ps_out=ps_out)
        self.assertEqual(check_busy_processes(adb, DEFAULT_BUSY_PROCESSES), ["llama-bench", "dolphin"])
        self.assertEqual(check_busy_processes(_FakeAdb(ps_out="")), [])

    def test_device_guard_acquires_holds_exec_lock_and_releases_only_if_acquired(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            adb = _FakeAdb()

            # Guard without explicit owner uses identifier-safe default (no colon)
            with device_guard(adb, lock_dir=lock_dir, command="tap") as default_info:
                self.assertIsNotNone(default_info)
                self.assertRegex(default_info["owner"], r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
                self.assertNotIn(":", default_info["owner"])

            # Guard acquires and releases when unlocked
            with device_guard(adb, owner="runner-1", lock_dir=lock_dir, command="tap") as info:
                self.assertIsNotNone(info)
                self.assertTrue(lock_status("pixel-10-pro-fold", lock_dir=lock_dir)["locked"])
                # .exec.lock is held LOCK_SH, so LOCK_EX | LOCK_NB must fail
                exec_fd = os.open(lock_dir / ".pixel-10-pro-fold.exec.lock", os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(exec_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(exec_fd)
            self.assertFalse(lock_status("pixel-10-pro-fold", lock_dir=lock_dir)["locked"])

            # Pre-acquired lock with matching owner: guard reuses and does NOT release on exit
            acquire_lock("pixel-10-pro-fold", owner="suite-owner", lock_dir=lock_dir)
            with device_guard(adb, owner="suite-owner", lock_dir=lock_dir):
                self.assertTrue(lock_status("pixel-10-pro-fold", lock_dir=lock_dir)["locked"])
            self.assertTrue(lock_status("pixel-10-pro-fold", lock_dir=lock_dir)["locked"])

            # Different owner is refused with exit 4
            with self.assertRaises(LockError) as ctx:
                with device_guard(adb, owner="intruder", lock_dir=lock_dir):
                    pass
            self.assertEqual(ctx.exception.exit_code, 4)

    def test_device_guard_refuses_quarantine_and_busy_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lock_dir.mkdir(mode=0o700)
            adb = _FakeAdb()

            q_path = lock_dir / "quarantine-pixel-10-pro-fold.json"
            q_path.write_text(json.dumps({"reason": "thermal-soak"}))
            with self.assertRaises(LockError) as ctx:
                with device_guard(adb, lock_dir=lock_dir):
                    pass
            self.assertEqual(ctx.exception.reason, "quarantined")
            q_path.unlink()

            busy_adb = _FakeAdb(ps_out="u0_a1 42 1 0 0 0 0 R winlator\n")
            with self.assertRaises(LockError) as ctx:
                with device_guard(busy_adb, lock_dir=lock_dir):
                    pass
            self.assertEqual(ctx.exception.reason, "busy")
            # Lock acquired before busy check must be cleaned up on refusal
            self.assertFalse(lock_status("pixel-10-pro-fold", lock_dir=lock_dir)["locked"])


if __name__ == "__main__":
    unittest.main()
