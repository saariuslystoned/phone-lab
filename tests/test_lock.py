"""Unit tests for phonelab.lock: cooperative locks, quarantine, symlinks, and busy-process guards."""
from __future__ import annotations

import fcntl
import io
import json
import os
import re
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from phonelab.__main__ import main as cli_main
from phonelab.adb import AdbError
from phonelab.journal import list_journal_paths
from phonelab.lock import (
    DEFAULT_BUSY_PROCESSES,
    LOCK_SCHEMA,
    QUARANTINE_SCHEMA,
    RECONCILE_SCHEMA,
    LockError,
    acquire_lock,
    acquire_lock_with_wait,
    check_busy_processes,
    device_guard,
    device_lock_key,
    lock_status,
    reconcile_lock,
    release_lock,
    renew_lock,
    resolve_lock_dir,
)


def setUpModule():
    # CLI subprocesses inherit this: never append to the live invocation log.
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"PHONELAB_METRICS_PATH": ""}))


class _FakeAdb:
    def __init__(self, tag="pixel-10-pro-fold", model="Pixel 10 Pro Fold", ps_out="", device_codename="", lock_key="",
                 adj=None):
        self.adj = adj or {}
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
        if args[0] == "cat" and args[1].endswith("/oom_score_adj"):
            value = self.adj.get(args[1].split("/")[2], "")
            if isinstance(value, Exception):
                raise value
            return value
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
            payload = acquire_lock(
                "pixel-10-pro-fold",
                owner="agent-a",
                ttl_s=60,
                lock_dir=lock_dir,
                workload="freesched",
                process_start_token="tok-v1",
            )
            self.assertEqual(payload["schema"], LOCK_SCHEMA)
            self.assertEqual(payload["owner"], "agent-a")
            self.assertEqual(payload["ttl_minutes"], 1)
            self.assertEqual(payload["ttl_seconds"], 60.0)
            self.assertEqual(payload["heartbeat_seq"], 0)
            self.assertEqual(payload["workload"], "freesched")
            self.assertEqual(payload["process_start_token"], "tok-v1")
            self.assertEqual(payload["pid"], os.getpid())
            self.assertEqual(payload["host"], socket.gethostname())
            self.assertRegex(payload["lease_id"], r"^[0-9a-f]{16}$")
            self.assertIsNone(payload["note"])
            self.assertIsNone(payload["iface"])
            self.assertIsNone(payload["adb_serial"])
            self.assertTrue(payload["acquired_at"].endswith("Z"))
            self.assertTrue(payload["heartbeat_at"].endswith("Z"))
            self.assertTrue(payload["expires_at"].endswith("Z"))

            dir_mode = stat.S_IMODE(lock_dir.stat().st_mode)
            file_mode = stat.S_IMODE((lock_dir / "pixel-10-pro-fold.json").stat().st_mode)
            self.assertEqual(dir_mode, 0o700)
            self.assertEqual(file_mode, 0o600)

            st = lock_status("pixel-10-pro-fold", lock_dir=lock_dir, token_probe=lambda _p: "tok-v1")
            self.assertTrue(st["locked"])
            self.assertFalse(st["quarantined"])
            self.assertEqual(st["lock"]["owner"], "agent-a")

            with self.assertRaises(LockError) as ctx:
                acquire_lock(
                    "pixel-10-pro-fold",
                    owner="agent-b",
                    ttl_s=60,
                    lock_dir=lock_dir,
                    token_probe=lambda _p: "tok-v1",
                )
            self.assertEqual(ctx.exception.exit_code, 4)

            renewed = renew_lock(
                "pixel-10-pro-fold",
                owner="agent-a",
                ttl_s=120,
                lock_dir=lock_dir,
                token_probe=lambda _p: "tok-v1",
            )
            self.assertGreater(renewed["expires_at_epoch"], payload["expires_at_epoch"])
            self.assertEqual(renewed["heartbeat_seq"], 1)
            self.assertEqual(renewed["ttl_seconds"], 120.0)
            self.assertEqual(renewed["workload"], "freesched")
            self.assertEqual(renewed["acquired_at"], payload["acquired_at"])

            renewed2 = renew_lock(
                "pixel-10-pro-fold",
                owner="agent-a",
                ttl_seconds=180,
                lock_dir=lock_dir,
                token_probe=lambda _p: "tok-v1",
            )
            self.assertEqual(renewed2["heartbeat_seq"], 2)
            self.assertEqual(renewed2["ttl_seconds"], 180.0)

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
            self.assertTrue(st_exp2["quarantined"])
            self.assertEqual(st_exp2["quarantine_reason"], "expired_holder")
            self.assertEqual(st_exp2["stale_holder"]["owner"], "legacy-owner")

            # Never perform a silent blind takeover of an expired lock until explicit reconciliation runs
            with self.assertRaises(LockError) as ctx_q:
                acquire_lock("pixel-9", owner="other", lock_dir=lock_dir)
            self.assertEqual(ctx_q.exception.reason, "quarantined")

            rec = reconcile_lock("pixel-9", owner="other", reason="verified idle device", lock_dir=lock_dir)
            self.assertTrue(rec["reconciled"])
            self.assertEqual(rec["schema"], RECONCILE_SCHEMA)
            self.assertEqual(rec["cleared_quarantine_reason"], "expired_holder")

            acquired = acquire_lock("pixel-9", owner="other", lock_dir=lock_dir)
            self.assertEqual(acquired["schema"], "smoky.device-lock.v1")

    def test_lock_status_redacts_adb_serial_and_inline_serials(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lock_dir.mkdir(mode=0o700)
            secret = "SYNTHSECRET999"
            (lock_dir / "lab-linux.json").write_text(
                json.dumps(
                    {
                        "schema": "smoky.device-lock.v1",
                        "device": "lab-linux",
                        "owner": "bench-owner",
                        "adb_serial": secret,
                        "command": f"adb -s {secret} shell test",
                        "expires_at_epoch": time.time() + 120,
                    }
                )
            )
            (lock_dir / "quarantine-lab-linux.json").write_text(
                json.dumps({"reason": f"thermal fault on {secret}", "serial": secret})
            )
            st = lock_status("lab-linux", lock_dir=lock_dir)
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

        adb_codename = _FakeAdb(device_codename="lab-linux")
        self.assertEqual(device_lock_key(adb_codename), "lab-linux")

        adb_collision = _FakeAdb(device_codename="lab-alpha", lock_key="lab-alpha-deadbe")
        self.assertEqual(device_lock_key(adb_collision), "lab-alpha-deadbe")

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

    def test_lease_holder_is_not_blocked_by_idle_background_apps_only(self):
        idle = "u0_a1 42 1 0 0 0 0 S com.example.winlator\n"
        second = "u0_a2 43 1 0 0 0 0 S com.example.dolphin\n"
        running = "u0_a1 42 1 0 0 0 0 R com.example.winlator\n"
        compute = "shell 77 1 0 0 0 0 S llama-server\n"
        cases = [
            ("cached", idle, {"42": "900\n"}, None),
            ("previous app", idle, {"42": "700\n"}, None),
            ("foreground", idle, {"42": "0\n"}, "busy"),
            ("foreground service", idle, {"42": "200\n"}, "busy"),
            ("background service", idle, {"42": "800\n"}, "busy"),
            ("running", running, {"42": "900\n"}, "busy"),
            ("one of two active", idle + second, {"42": "900\n", "43": "0\n"}, "busy"),
            ("same name, one active", idle + idle.replace("42", "44"), {"42": "900\n", "44": "0\n"}, "busy"),
            ("compute", idle + compute, {"42": "900\n", "77": "900\n"}, "busy"),
            ("unreadable", idle, {}, "busy"),
            ("probe error", idle, {"42": AdbError("denied")}, "busy"),
            ("unparseable row", "com.example.winlator\n", {}, "busy"),
        ]
        for name, ps_out, adj, reason in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                adb = _FakeAdb(ps_out=ps_out, adj=adj)
                acquire_lock("pixel-10-pro-fold", owner="holder", lock_dir=tmp, track_pid=False)

                def attempt(owner, command):
                    try:
                        with device_guard(adb, owner=owner, lock_dir=tmp, command=command):
                            return None
                    except LockError as exc:
                        return exc.reason

                for command in ("launch", "rm-staged", "bench"):
                    self.assertEqual(attempt("holder", command), reason)
                    self.assertEqual(attempt("other", command), "locked")
                    self.assertEqual(attempt(None, command), "locked")

    def test_idle_background_app_still_blocks_without_a_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            adb = _FakeAdb(ps_out="u0_a1 42 1 0 0 0 0 S winlator\n", adj={"42": "900\n"})
            with self.assertRaises(LockError) as ctx:
                with device_guard(adb, owner="nobody", lock_dir=tmp, command="launch"):
                    pass
            self.assertEqual(ctx.exception.reason, "busy")


class AcquireWaitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli_main(["lock", "acquire", "--device-key", "synth-lab", "--lock-dir", self.tmp, "--json", *args])
        return rc, json.loads(out.getvalue())

    def test_waiter_acquires_within_two_seconds_of_release_and_keeps_holder_journal(self):
        acquire_lock("synth-lab", owner="first", lock_dir=self.tmp, session=True, journal_role="lab")
        released = []

        def release():
            time.sleep(1.5)  # long enough for the poll interval to back off
            self.assertEqual([j["status"] for _p, j in list_journal_paths(Path(self.tmp), "synth-lab")], ["open"])
            released.append(time.monotonic())
            release_lock("synth-lab", owner="first", lock_dir=self.tmp)

        thread = threading.Thread(target=release)
        thread.start()
        try:
            rc, payload = self.cli("--owner", "second", "--wait-timeout", "20")
            acquired = time.monotonic()
        finally:
            thread.join()
        self.assertEqual(rc, 0, payload)
        self.assertEqual(payload["lock"]["owner"], "second")
        self.assertEqual(len(released), 1)
        self.assertLess(acquired - released[0], 2.0)

    def test_refused_acquire_leaves_live_session_journal_open(self):
        acquire_lock("synth-lab", owner="first", lock_dir=self.tmp, session=True, journal_role="lab")
        rc, payload = self.cli("--owner", "second")
        self.assertEqual((rc, payload["reason"]), (4, "locked"))
        self.assertEqual([j["status"] for _p, j in list_journal_paths(Path(self.tmp), "synth-lab")], ["open"])

    def test_wait_timeout_is_bounded_and_default_does_not_wait(self):
        acquire_lock("synth-lab", owner="first", lock_dir=self.tmp)
        with mock.patch("phonelab.lock.time.sleep") as sleep:
            rc, payload = self.cli("--owner", "second")
            sleep.assert_not_called()
        self.assertEqual((rc, payload["reason"]), (4, "locked"))
        rc, payload = self.cli("--owner", "second", "--wait-timeout", "0.2")
        self.assertEqual((rc, payload["reason"], payload["retryable"]), (4, "timeout", True))
        self.assertIn("first", payload["error"])
        for bad in ("-1", "nan", "inf"):
            rc, payload = self.cli("--owner", "second", f"--wait-timeout={bad}")
            self.assertEqual((rc, payload["reason"]), (2, "invalid_timeout"))

    def test_wait_surfaces_quarantine_immediately(self):
        acquire_lock("synth-lab", owner="first", lock_dir=self.tmp, ttl_s=0.2)
        t0 = time.monotonic()
        with self.assertRaises(LockError) as ctx:
            acquire_lock_with_wait("synth-lab", owner="second", lock_dir=self.tmp, wait_timeout_s=30)
        self.assertEqual(ctx.exception.reason, "quarantined")
        self.assertLess(time.monotonic() - t0, 10)


class StaleHolderQuarantineAndReconcileTests(unittest.TestCase):
    def test_dead_holder_pid_transitions_to_quarantine_and_blocks_acquire(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            acquire_lock(
                "pixel-10-pro-fold",
                owner="gpu-worker",
                ttl_s=600,
                lock_dir=lock_dir,
                pid=987654,
                workload="gpu",
            )

            def fake_kill(pid: int, sig: int) -> None:
                if pid == 987654:
                    raise ProcessLookupError(3, "No such process")

            with mock.patch("phonelab.lock.os.kill", side_effect=fake_kill):
                with self.assertRaises(LockError) as ctx:
                    acquire_lock("pixel-10-pro-fold", owner="tpu-worker", lock_dir=lock_dir)
                self.assertEqual(ctx.exception.reason, "quarantined")

                st = lock_status("pixel-10-pro-fold", lock_dir=lock_dir)
                self.assertFalse(st["locked"])
                self.assertTrue(st["quarantined"])
                self.assertEqual(st["quarantine_reason"], "dead_holder_pid")
                self.assertEqual(st["stale_holder"]["owner"], "gpu-worker")
                self.assertEqual(st["stale_holder"]["workload"], "gpu")
                self.assertEqual(st["quarantine"]["schema"], QUARANTINE_SCHEMA)

    def test_mismatched_process_start_token_quarantines_recycled_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            acquire_lock(
                "pixel-10-pro-fold",
                owner="tpu-worker",
                ttl_s=600,
                lock_dir=lock_dir,
                process_start_token="incarnation-1",
                workload="edgetpu",
            )
            st = lock_status(
                "pixel-10-pro-fold",
                lock_dir=lock_dir,
                token_probe=lambda _pid: "incarnation-2",
            )
            self.assertFalse(st["locked"])
            self.assertTrue(st["quarantined"])
            self.assertEqual(st["quarantine_reason"], "dead_holder_pid")
            self.assertEqual(st["stale_holder"]["process_start_token"], "incarnation-1")

    def test_remote_host_lock_does_not_check_local_pid_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            acquire_lock(
                "pixel-10-pro-fold",
                owner="remote-worker",
                ttl_s=600,
                lock_dir=lock_dir,
                pid=999991,
                host="other-lab-host.local",
            )
            st = lock_status("pixel-10-pro-fold", lock_dir=lock_dir)
            self.assertTrue(st["locked"])
            self.assertFalse(st["quarantined"])

    def test_device_guard_quarantines_expired_lock_instead_of_blind_takeover(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lock_dir.mkdir(mode=0o700)
            (lock_dir / "pixel-10-pro-fold.json").write_text(
                json.dumps(
                    {
                        "schema": LOCK_SCHEMA,
                        "device": "pixel-10-pro-fold",
                        "owner": "stalled-runner",
                        "expires_at_epoch": time.time() - 5,
                    }
                )
            )
            adb = _FakeAdb()
            with self.assertRaises(LockError) as ctx:
                with device_guard(adb, owner="next-runner", lock_dir=lock_dir):
                    pass
            self.assertEqual(ctx.exception.reason, "quarantined")
            st = lock_status("pixel-10-pro-fold", lock_dir=lock_dir)
            self.assertTrue(st["quarantined"])
            self.assertEqual(st["quarantine_reason"], "expired_holder")

    def test_reconcile_verifies_stale_holder_gone_and_runs_device_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lock_dir.mkdir(mode=0o700)
            (lock_dir / "pixel-10-pro-fold.json").write_text(
                json.dumps(
                    {
                        "schema": LOCK_SCHEMA,
                        "device": "pixel-10-pro-fold",
                        "owner": "hung-bench",
                        "pid": 777777,
                        "host": socket.gethostname(),
                        "expires_at_epoch": time.time() - 30,
                    }
                )
            )

            # 1. If stale holder PID is still alive on host, reconcile refuses
            with self.assertRaises(LockError) as ctx_alive:
                reconcile_lock(
                    "pixel-10-pro-fold",
                    owner="operator-1",
                    reason="attempt cleanup",
                    lock_dir=lock_dir,
                    pid_probe=lambda _pid: True,
                )
            self.assertEqual(ctx_alive.exception.reason, "stale_holder_alive")
            self.assertTrue(lock_status("pixel-10-pro-fold", lock_dir=lock_dir)["quarantined"])

            # 2. If stale holder is gone, but device_probe reports dirty state, reconcile refuses
            with self.assertRaises(LockError) as ctx_dirty:
                reconcile_lock(
                    "pixel-10-pro-fold",
                    owner="operator-1",
                    reason="attempt cleanup",
                    lock_dir=lock_dir,
                    pid_probe=lambda _pid: False,
                    device_probe=lambda: {"ok": False, "error": "GPU wedged at max_freq"},
                )
            self.assertEqual(ctx_dirty.exception.reason, "reconcile_failed")
            self.assertTrue(lock_status("pixel-10-pro-fold", lock_dir=lock_dir)["quarantined"])

            # 3. Once stale holder is gone and device_probe passes, quarantine clears and metadata persists
            probe_calls: list[object] = []
            adb = _FakeAdb()

            def clean_probe(dev_adb: object) -> dict:
                probe_calls.append(dev_adb)
                return {"ok": True, "gpu_wedged": False, "temp_c": 35.2}

            rec = reconcile_lock(
                "pixel-10-pro-fold",
                owner="operator-1",
                reason="verified processes dead and GPU idle",
                lock_dir=lock_dir,
                adb=adb,
                pid_probe=lambda _pid: False,
                device_probe=clean_probe,
            )
            self.assertEqual(probe_calls, [adb])
            self.assertTrue(rec["reconciled"])
            self.assertTrue(rec["was_quarantined"])
            self.assertEqual(rec["cleared_quarantine_reason"], "expired_holder")
            self.assertEqual(rec["device_probe"]["temp_c"], 35.2)

            st_after = lock_status("pixel-10-pro-fold", lock_dir=lock_dir)
            self.assertFalse(st_after["quarantined"])
            self.assertFalse(st_after["locked"])
            self.assertEqual(st_after["last_reconciliation"]["owner"], "operator-1")

            # 4. Next clean acquire succeeds, and reconcile refuses to clobber a live healthy lock
            fresh = acquire_lock("pixel-10-pro-fold", owner="freesched-1", lock_dir=lock_dir, workload="freesched")
            self.assertEqual(fresh["owner"], "freesched-1")
            with self.assertRaises(LockError) as ctx_live:
                reconcile_lock(
                    "pixel-10-pro-fold",
                    owner="intruder",
                    reason="try steal",
                    lock_dir=lock_dir,
                )
            self.assertEqual(ctx_live.exception.reason, "active_holder")

    def test_session_recipe_survives_a_new_shell_per_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            def shell(command, *extra):
                # `; exit $?` keeps sh as a real parent process that is dead by the next call.
                argv = [sys.executable, "-m", "phonelab", "lock", command, "--device-key", "test-device",
                        "--lock-dir", tmp, *extra, "--json"]
                proc = subprocess.run(["sh", "-c", shlex.join(argv) + "; exit $?"], capture_output=True, text=True,
                                      cwd=Path(__file__).resolve().parent.parent)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                return json.loads(proc.stdout)

            owner = ("--owner", "driver")
            lease = shell("acquire", "--session", *owner, "--ttl", "900")["lock"]
            self.assertIsNone(lease["pid"])
            self.assertIsNone(lease["process_start_token"])
            self.assertIsNone(shell("renew", *owner, "--ttl", "900")["lock"]["pid"])
            self.assertIsNone(shell("acquire", *owner, "--ttl", "900")["lock"]["pid"])
            status = shell("status")
            self.assertTrue(status["locked"])
            self.assertFalse(status["quarantined"])
            # The holder can drive an active UI app from any shell; other owners cannot.
            adb = _FakeAdb(lock_key="test-device", ps_out="u0_a1 42 1 0 0 0 0 R winlator\n")
            with device_guard(adb, owner="driver", lock_dir=tmp, command="tap"):
                pass
            with self.assertRaises(LockError) as ctx:
                with device_guard(adb, owner="other", lock_dir=tmp, command="tap"):
                    pass
            self.assertEqual(ctx.exception.reason, "locked")
            self.assertTrue(shell("release", *owner)["released"])

    def test_cli_lock_without_pid_still_expires_into_quarantine(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            args = ["lock", "acquire", "--device-key", "test-device", "--lock-dir", tmp, "--owner", "driver"]
            self.assertEqual(cli_main([*args, "--ttl", "0.05"]), 0)
            time.sleep(0.1)
            self.assertEqual(lock_status("test-device", lock_dir=tmp)["quarantine_reason"], "expired_holder")

    def test_cli_process_start_token_requires_pid(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            rc = cli_main(["lock", "acquire", "--device-key", "test-device", "--lock-dir", tmp,
                           "--process-start-token", "incarnation-1", "--json"])
            self.assertEqual(rc, 2)
            self.assertFalse(lock_status("test-device", lock_dir=tmp)["locked"])

    def test_cli_reacquire_keeps_explicit_holder(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            args = ["lock", "acquire", "--device-key", "test-device", "--lock-dir", tmp, "--owner", "driver"]
            self.assertEqual(cli_main([*args, "--pid", str(os.getpid())]), 0)
            self.assertEqual(cli_main(args), 0)
            self.assertEqual(lock_status("test-device", lock_dir=tmp)["lock"]["pid"], os.getpid())

    def test_cli_explicit_dead_pid_still_quarantines(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            rc = cli_main(["lock", "acquire", "--device-key", "test-device", "--lock-dir", tmp,
                           "--owner", "driver", "--pid", "987654", "--json"])
            self.assertEqual(rc, 0)
            with mock.patch("phonelab.lock.os.kill", side_effect=ProcessLookupError):
                status = lock_status("test-device", lock_dir=tmp)
            self.assertEqual(status["stale_holder"]["pid"], 987654)
            self.assertEqual(status["quarantine_reason"], "dead_holder_pid")

    def test_cli_lock_reconcile_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "pixel-10-pro-fold.json").write_text(
                json.dumps(
                    {
                        "schema": LOCK_SCHEMA,
                        "device": "pixel-10-pro-fold",
                        "owner": "expired-cli-job",
                        "expires_at_epoch": time.time() - 60,
                    }
                )
            )
            # Ordinary CLI acquire is refused with exit 4 (quarantined)
            acq_err = io.StringIO()
            with redirect_stdout(acq_err):
                rc_err = cli_main(
                    [
                        "lock",
                        "acquire",
                        "--device-key",
                        "pixel-10-pro-fold",
                        "--owner",
                        "next-job",
                        "--lock-dir",
                        tmp,
                        "--json",
                    ]
                )
            self.assertEqual(rc_err, 4)
            self.assertEqual(json.loads(acq_err.getvalue())["reason"], "quarantined")

            # CLI reconcile clears quarantine
            rec_out = io.StringIO()
            with redirect_stdout(rec_out):
                rc_rec = cli_main(
                    [
                        "lock",
                        "reconcile",
                        "--device-key",
                        "pixel-10-pro-fold",
                        "--owner",
                        "next-job",
                        "--reason",
                        "host and device checked clean",
                        "--lock-dir",
                        tmp,
                        "--json",
                    ]
                )
            self.assertEqual(rc_rec, 0)
            rec_payload = json.loads(rec_out.getvalue())
            self.assertTrue(rec_payload["ok"])
            self.assertTrue(rec_payload["reconciled"])
            self.assertEqual(rec_payload["cleared_quarantine_reason"], "expired_holder")

            # Subsequent CLI acquire succeeds
            acq_ok = io.StringIO()
            with redirect_stdout(acq_ok):
                rc_ok = cli_main(
                    [
                        "lock",
                        "acquire",
                        "--device-key",
                        "pixel-10-pro-fold",
                        "--owner",
                        "next-job",
                        "--workload",
                        "edgetpu",
                        "--lock-dir",
                        tmp,
                        "--json",
                    ]
                )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(json.loads(acq_ok.getvalue())["lock"]["workload"], "edgetpu")


if __name__ == "__main__":
    unittest.main()
