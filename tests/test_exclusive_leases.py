"""Unit and multi-process concurrency tests for D3-D5 exclusive leases, authority, quiescence, and quarantine."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from phonelab.__main__ import build_parser, main as cli_main
from phonelab.adb import AdbError
from phonelab.devices import assert_lab_role_for_exec, resolve_pool_lock_key
from phonelab.lock import (
    DEFAULT_SHORT_LEASE_TTL_S,
    ENV_LEASE_DEVICE,
    ENV_LEASE_GENERATION,
    ENV_LEASE_OWNER,
    ENV_LEASE_TOKEN,
    LockError,
    _parse_darwin_mount,
    _parse_proc_mounts,
    acquire_lock,
    check_adb_server_authority,
    check_authority_host,
    check_lock_fs_local,
    device_guard,
    is_session_owned_helper,
    lock_status,
    reconcile_lock,
    release_lock,
    renew_lock,
    run_under_lock,
    transition_lease_phase,
    uiautomation_guard,
)
from phonelab.registry import build_describe_payload, verify_typed_spec_parity
from phonelab.uiautomator import dump_uiautomator_tree

REPO_ROOT = Path(__file__).resolve().parent.parent


def setUpModule():
    # CLI subprocesses inherit this: never append to the live invocation log.
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"PHONELAB_METRICS_PATH": ""}))


class _FakeAdb:
    def __init__(self, lock_key: str = "synth-lab", ps_out: str = "") -> None:
        self.lock_key = lock_key
        self.tag = lock_key
        self.model = "Synth Lab Phone"
        self.device_codename = lock_key
        self.hardware_id = "deadbeef"
        self.serial = "SYNTH_DEVICE_SERIAL_01"
        self.ps_out = ps_out

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>")

    def shell(self, *args: str, timeout: float = 15) -> str:
        if args[:2] == ("ps", "-A"):
            return self.ps_out
        if args[0] == "uiautomator":
            return "UI hierchary dumped to: /data/local/tmp/t.xml\n"
        if args[0] == "cat":
            return "<hierarchy><node text='ok' package='com.example.app' bounds='[0,0][10,10]'/></hierarchy>"
        return ""


def _write_pool(path: Path, *, host: str = "local", devices: list[dict] | None = None) -> Path:
    path.write_text(
        json.dumps(
            {
                "host": host,
                "devices": devices
                if devices is not None
                else [
                    {"alias": "synth-lab", "mode": "adb", "role": "lab", "codename": "synth-lab"},
                    {"alias": "synth-personal", "mode": "adb", "role": "personal", "codename": "synth-personal"},
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


class D3AuthorityTests(unittest.TestCase):
    def test_foreign_adb_server_env_rejected_and_local_allowed(self):
        for good_env in (
            {},
            {"ANDROID_ADB_SERVER_HOST": "localhost"},
            {"ANDROID_ADB_SERVER_HOST": "127.0.0.1"},
            {"ANDROID_ADB_SERVER_HOST": "::1"},
            {"ADB_SERVER_SOCKET": "localfilesystem:/tmp/adb.sock"},
            {"ADB_SERVER_SOCKET": "localabstract:adb"},
            {"ADB_SERVER_SOCKET": "tcp:localhost:5037"},
            {"ADB_SERVER_SOCKET": "tcp:127.0.0.1:5037"},
            {"ADB_SERVER_SOCKET": "tcp:[::1]:5037"},
        ):
            check_adb_server_authority(good_env)

        for bad_env in (
            {"ANDROID_ADB_SERVER_HOST": "192.0.2.10"},
            {"ANDROID_ADB_SERVER_HOST": "other-host.example"},
            {"ADB_SERVER_SOCKET": "tcp:192.0.2.10:5037"},
            {"ADB_SERVER_SOCKET": "tcp:remote-host:5037"},
            {"ADB_SERVER_SOCKET": "tcp:0.0.0.0:5037"},
        ):
            with self.assertRaises(LockError) as ctx:
                check_adb_server_authority(bad_env)
            self.assertEqual(ctx.exception.reason, "foreign_adb_server")
            self.assertEqual(ctx.exception.exit_code, 4)
            self.assertFalse(ctx.exception.retryable)

    def test_network_fs_lock_paths_rejected_and_parsers(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            for fs_type in ("nfs", "nfs4", "cifs", "smbfs", "fuse.sshfs", "9p", "glusterfs", "ceph"):
                with self.assertRaises(LockError) as ctx:
                    check_lock_fs_local(p, fs_type_probe=lambda _p, t=fs_type: t)
                self.assertEqual(ctx.exception.reason, "network_fs")
                self.assertFalse(ctx.exception.retryable)
            for local_fs in ("apfs", "ext4", "xfs", "tmpfs", None):
                check_lock_fs_local(p, fs_type_probe=lambda _p, t=local_fs: t)

        proc_sample = "/dev/nvme0n1p1 / ext4 rw 0 0\nserver:/export /mnt/locks nfs4 rw 0 0\n"
        self.assertEqual(_parse_proc_mounts(proc_sample), [("/", "ext4"), ("/mnt/locks", "nfs4")])
        darwin_sample = (
            "/dev/disk3s1s1 on / (apfs, sealed, local)\n"
            "nas:/locks on /Volumes/locks (nfs, nodev, nosuid)\n"
        )
        self.assertEqual(_parse_darwin_mount(darwin_sample), [("/", "apfs"), ("/Volumes/locks", "nfs")])

    def test_conflicting_authority_host_rejected_and_status_reports_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            with self.assertRaises(LockError) as ctx:
                check_authority_host(pool_host="remote-host.example", local_host="local-host.example")
            self.assertEqual(ctx.exception.reason, "authority_conflict")

            check_authority_host(pool_host="local", local_host="local-host.example")
            check_authority_host(pool_host="local-host.example", local_host="local-host.example")

            # Existing lock owned by another authority_host blocks acquire/renew
            acquire_lock(
                "synth-lab",
                owner="remote-a",
                lock_dir=lock_dir,
                host="other-lab-host.example",
                authority_host="other-lab-host.example",
            )
            st = lock_status("synth-lab", lock_dir=lock_dir)
            self.assertTrue(st["locked"])
            self.assertTrue(st["authority_conflict"])
            self.assertEqual(st["authority_host"], "other-lab-host.example")

            with self.assertRaises(LockError) as ctx2:
                acquire_lock("synth-lab", owner="remote-a", lock_dir=lock_dir)
            self.assertEqual(ctx2.exception.reason, "authority_conflict")

            with self.assertRaises(LockError) as ctx3:
                renew_lock("synth-lab", owner="remote-a", lock_dir=lock_dir)
            self.assertEqual(ctx3.exception.reason, "authority_conflict")

    def test_ambiguous_selectors_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = _write_pool(
                Path(tmp) / "pool.json",
                devices=[
                    {"alias": "dev-1", "mode": "adb", "role": "lab", "codename": "dup-codename"},
                    {"alias": "dev-2", "mode": "adb", "role": "lab", "codename": "dup-codename"},
                ],
            )
            with self.assertRaises(AdbError) as ctx:
                resolve_pool_lock_key("dup-codename", pool_config=pool)
            self.assertIn("ambiguous", str(ctx.exception).lower())

            rc, out, _ = _run_cli(["lock", "status", "--device-key", "dev-1", "--device", "dev-1", "--json"])
            self.assertEqual(rc, 2)
            payload = json.loads(out)
            self.assertEqual(payload["reason"], "ambiguous_selector")

    def test_shared_kernel_lock_excludes_concurrent_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            ready_file = Path(tmp) / "ready"
            holder = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    textwrap.dedent(
                        f"""
                        import time
                        from pathlib import Path
                        from phonelab.lock import run_under_lock
                        run_under_lock(
                            "synth-lab",
                            [sys.executable, "-c", "import time; Path({str(ready_file)!r}).write_text('ok'); time.sleep(0.8)"],
                            owner="proc-1",
                            lock_dir={str(lock_dir)!r},
                            wait_timeout_s=0.0,
                        )
                        """
                    ).replace(
                        "from phonelab.lock import run_under_lock",
                        "import sys\nfrom phonelab.lock import run_under_lock",
                    ).replace(
                        "Path(",
                        "__import__('pathlib').Path(",
                    ),
                ],
                cwd=str(REPO_ROOT),
            )
            try:
                deadline = time.monotonic() + 5.0
                while not ready_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready_file.exists(), "holder did not start")

                # lock status reports contention as data with exit 0
                rc, out, _ = _run_cli(["lock", "status", "--device-key", "synth-lab", "--lock-dir", str(lock_dir), "--json"])
                self.assertEqual(rc, 0)
                st = json.loads(out)
                self.assertTrue(st["locked"])
                self.assertTrue(st["busy"])
                self.assertTrue(st["contended"])
                self.assertEqual(st["generation"], 1)
                self.assertIsNotNone(st["heartbeat_age_s"])
                self.assertNotIn("lease_token", out)
                self.assertNotIn("token_sha256", out)

                # Contending process times out cleanly past bounded wait deadline
                with self.assertRaises(LockError) as ctx:
                    run_under_lock(
                        "synth-lab",
                        [sys.executable, "-c", "print('should-not-run')"],
                        owner="proc-2",
                        lock_dir=lock_dir,
                        wait_timeout_s=0.15,
                        install_signal_handlers=False,
                    )
                self.assertEqual(ctx.exception.reason, "timeout")

                # Contending process with longer deadline succeeds after holder releases
                res = run_under_lock(
                    "synth-lab",
                    [sys.executable, "-c", "pass"],
                    owner="proc-3",
                    lock_dir=lock_dir,
                    wait_timeout_s=3.0,
                    install_signal_handlers=False,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["generation"], 2)
                self.assertGreater(res["lease_wait_ms"], 0)
            finally:
                holder.wait(timeout=5.0)


class D4LeaseAndRunTests(unittest.TestCase):
    def test_private_credentials_permissions_monotonic_generations_and_ownership_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lease1 = acquire_lock("synth-lab", owner="agent-a", lock_dir=lock_dir, ttl_s=60)
            gen1 = lease1["generation"]
            tok1 = lease1["lease_token"]
            self.assertEqual(gen1, 1)
            self.assertGreaterEqual(len(tok1), 64)

            token_file = lock_dir / ".synth-lab.token"
            meta_file = lock_dir / "synth-lab.json"
            self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(meta_file.stat().st_mode), 0o600)
            self.assertNotIn(tok1, meta_file.read_text(encoding="utf-8"))

            # Status never leaks raw token or digest
            st = lock_status("synth-lab", lock_dir=lock_dir)
            dumped = json.dumps(st)
            self.assertNotIn(tok1, dumped)
            self.assertNotIn("token_sha256", dumped)
            self.assertNotIn("lease_token", dumped)
            self.assertEqual(st["generation"], 1)

            # Wrong token and wrong generation are rejected on renew and release
            with self.assertRaises(LockError) as ctx_tok:
                renew_lock("synth-lab", owner="agent-a", token="wrong-token", generation=gen1, lock_dir=lock_dir)
            self.assertEqual(ctx_tok.exception.reason, "invalid_credentials")

            with self.assertRaises(LockError) as ctx_gen:
                renew_lock("synth-lab", owner="agent-a", token=tok1, generation=gen1 + 1, lock_dir=lock_dir)
            self.assertEqual(ctx_gen.exception.reason, "generation_mismatch")

            with self.assertRaises(LockError) as ctx_rel_tok:
                release_lock("synth-lab", owner="agent-a", token="wrong-token", generation=gen1, lock_dir=lock_dir)
            self.assertEqual(ctx_rel_tok.exception.reason, "invalid_credentials")

            with self.assertRaises(LockError) as ctx_rel_gen:
                release_lock("synth-lab", owner="agent-a", token=tok1, generation=999, lock_dir=lock_dir)
            self.assertEqual(ctx_rel_gen.exception.reason, "generation_mismatch")

            # Correct token + generation succeed
            renewed = renew_lock("synth-lab", owner="agent-a", token=tok1, generation=gen1, ttl_s=90, lock_dir=lock_dir)
            self.assertEqual(renewed["generation"], 1)
            self.assertEqual(renewed["heartbeat_seq"], 1)

            rel = release_lock("synth-lab", owner="agent-a", token=tok1, generation=gen1, lock_dir=lock_dir)
            self.assertTrue(rel["released"])
            self.assertFalse(token_file.exists())

            # Next lease gets strictly monotonic generation 2
            lease2 = acquire_lock("synth-lab", owner="agent-b", lock_dir=lock_dir, ttl_s=60)
            self.assertEqual(lease2["generation"], 2)
            self.assertNotEqual(lease2["lease_token"], tok1)

    def test_lock_run_heartbeat_renewal_and_nested_env_inheritance(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            out_json = Path(tmp) / "nested.json"
            child_script = textwrap.dedent(
                f"""
                import json, os, time
                from pathlib import Path
                from phonelab.lock import device_guard, run_under_lock, lock_status

                time.sleep(0.35)
                st = lock_status("synth-lab", lock_dir={str(lock_dir)!r})
                class _A:
                    lock_key = "synth-lab"
                    def shell(self, *a, **kw): return ""
                with device_guard(_A(), lock_dir={str(lock_dir)!r}, command="tap") as info:
                    nested_gen = info["generation"]
                nested_run = run_under_lock(
                    "synth-lab",
                    [{sys.executable!r}, "-c", "pass"],
                    lock_dir={str(lock_dir)!r},
                    wait_timeout_s=0.1,
                    install_signal_handlers=False,
                )
                Path({str(out_json)!r}).write_text(json.dumps({{
                    "has_token": bool(os.environ.get({ENV_LEASE_TOKEN!r})),
                    "env_gen": int(os.environ.get({ENV_LEASE_GENERATION!r})),
                    "env_owner": os.environ.get({ENV_LEASE_OWNER!r}),
                    "env_device": os.environ.get({ENV_LEASE_DEVICE!r}),
                    "nested_gen": nested_gen,
                    "nested_run_nested": nested_run["nested"],
                    "nested_run_gen": nested_run["generation"],
                    "hb_seq_seen": st["lock"]["heartbeat_seq"],
                }}))
                """
            )
            res = run_under_lock(
                "synth-lab",
                [sys.executable, "-c", child_script],
                owner="outer-owner",
                lock_dir=lock_dir,
                ttl_s=2.0,
                heartbeat_interval_s=0.08,
                install_signal_handlers=False,
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["quarantined"])
            self.assertTrue(res["quiesced"])
            self.assertGreaterEqual(res["heartbeat_count"], 1)
            self.assertEqual(res["generation"], 1)

            data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertTrue(data["has_token"])
            self.assertEqual(data["env_gen"], 1)
            self.assertEqual(data["env_owner"], "outer-owner")
            self.assertEqual(data["env_device"], "synth-lab")
            self.assertEqual(data["nested_gen"], 1)
            self.assertTrue(data["nested_run_nested"])
            self.assertEqual(data["nested_run_gen"], 1)
            self.assertGreaterEqual(data["hb_seq_seen"], 1)

            # Outer lease released cleanly after exit
            self.assertFalse(lock_status("synth-lab", lock_dir=lock_dir)["locked"])

    def test_auto_short_lease_uses_short_ttl_and_requires_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            adb = _FakeAdb()
            with device_guard(adb, owner="auto-1", lock_dir=lock_dir, command="tap") as info:
                self.assertEqual(info["ttl_seconds"], DEFAULT_SHORT_LEASE_TTL_S)
                self.assertEqual(info["mode"], "auto_short")
                self.assertTrue(info["require_credentials"])
                self.assertEqual(info["generation"], 1)

                # Foreign caller presenting only the same owner string is rejected
                with self.assertRaises(LockError) as ctx:
                    renew_lock("synth-lab", owner="auto-1", lock_dir=lock_dir)
                self.assertEqual(ctx.exception.reason, "generation_mismatch")

            self.assertFalse(lock_status("synth-lab", lock_dir=lock_dir)["locked"])

    def test_lock_run_signal_cancellation_terminates_managed_group_and_sigkill_escalation(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            pool = _write_pool(Path(tmp) / "pool.json")
            pid_file = Path(tmp) / "pids.json"
            child_code = textwrap.dedent(
                f"""
                import json, os, signal, subprocess, sys, time
                from pathlib import Path
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                gc = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"])
                Path({str(pid_file)!r}).write_text(json.dumps({{"child": os.getpid(), "grandchild": gc.pid, "pgid": os.getpgrp()}}))
                time.sleep(30)
                """
            )
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "phonelab",
                    "lock",
                    "run",
                    "--device-key",
                    "synth-lab",
                    "--pool-config",
                    str(pool),
                    "--lock-dir",
                    str(lock_dir),
                    "--grace-s",
                    "0.2",
                    "--ttl",
                    "10",
                    "--json",
                    "--",
                    sys.executable,
                    "-c",
                    child_code,
                ],
                cwd=str(REPO_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + 5.0
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(pid_file.exists(), "managed child group did not start")
            pids = json.loads(pid_file.read_text(encoding="utf-8"))

            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=5.0)
            self.assertEqual(proc.returncode, 128 + signal.SIGTERM, stderr)
            payload = json.loads(stdout)
            self.assertTrue(payload["cancelled"])
            self.assertTrue(payload["quiesced"])
            self.assertFalse(payload["quarantined"])
            self.assertNotIn("lease_token", stdout)

            # Both child and SIGTERM-ignoring grandchild must be confirmed dead
            for label, target_pid in (("child", pids["child"]), ("grandchild", pids["grandchild"])):
                alive = True
                end = time.monotonic() + 2.0
                while time.monotonic() < end:
                    try:
                        os.kill(target_pid, 0)
                    except ProcessLookupError:
                        alive = False
                        break
                    time.sleep(0.02)
                self.assertFalse(alive, f"{label} pid {target_pid} survived quiescence")

            self.assertFalse(lock_status("synth-lab", lock_dir=lock_dir)["locked"])

    def test_describe_registry_parity_includes_lock_run(self):
        parser = build_parser(raise_on_error=True)
        self.assertEqual(verify_typed_spec_parity(parser), [])
        payload = build_describe_payload(parser)
        by_name = {c["command"]: c for c in payload["commands"]}
        self.assertIn("lock run", by_name)
        self.assertTrue(by_name["lock run"]["passthrough_delimiter"])
        self.assertTrue(by_name["lock run"]["uses_lock"])


class D5ExclusivityUiautoQuarantineAndRoleTests(unittest.TestCase):
    def test_uiautomation_guard_serializes_threads_even_within_active_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            adb = _FakeAdb()
            active = 0
            max_active = 0
            guard = threading.Lock()
            errors: list[BaseException] = []

            with device_guard(adb, owner="ui-owner", lock_dir=lock_dir, command="tap"):
                def _worker() -> None:
                    nonlocal active, max_active
                    try:
                        with uiautomation_guard(adb, lock_dir=lock_dir, wait_timeout_s=5.0):
                            with guard:
                                active += 1
                                max_active = max(max_active, active)
                            time.sleep(0.08)
                            with guard:
                                active -= 1
                    except BaseException as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=_worker) for _ in range(3)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5.0)

            self.assertEqual(errors, [])
            self.assertEqual(max_active, 1)

            # dump_uiautomator_tree integrates cleanly with uiautomation_guard
            tree = dump_uiautomator_tree(adb, logical_id=0, device_path="/data/local/tmp/t.xml", lock_dir=lock_dir)
            self.assertTrue(tree["ok"])

    def test_session_owned_helper_exemption_and_phase_transitions(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lease = acquire_lock("synth-lab", owner="sess-1", lock_dir=lock_dir, phase="idle")
            tok = lease["lease_token"]
            gen = lease["generation"]

            # Phase transitions across idle -> ui -> compute
            ui_l = transition_lease_phase("synth-lab", owner="sess-1", token=tok, generation=gen, phase="ui", lock_dir=lock_dir)
            self.assertEqual(ui_l["phase"], "ui")
            cmp_l = transition_lease_phase("synth-lab", owner="sess-1", token=tok, generation=gen, phase="compute", lock_dir=lock_dir)
            self.assertEqual(cmp_l["phase"], "compute")

            # Wrong owner / wrong phase rejected
            with self.assertRaises(LockError) as ctx_p:
                transition_lease_phase("synth-lab", owner="sess-1", token=tok, generation=gen, phase="bogus", lock_dir=lock_dir)
            self.assertEqual(ctx_p.exception.reason, "invalid_phase")

            with self.assertRaises(LockError) as ctx_o:
                transition_lease_phase("synth-lab", owner="other", token=tok, generation=gen, phase="idle", lock_dir=lock_dir)
            self.assertEqual(ctx_o.exception.reason, "owner_mismatch")

            # Helper exemption requires valid credentials & session ownership for require_credentials leases
            strict_record = {
                "owner": "sess-1",
                "pid": os.getpid(),
                "pgid": os.getpgrp(),
                "host": socket.gethostname(),
                "generation": gen,
                "token_sha256": lease["token_sha256"],
                "require_credentials": True,
            }
            self.assertTrue(
                is_session_owned_helper(strict_record, device="synth-lab", owner="sess-1", token=tok, generation=gen)
            )
            self.assertFalse(
                is_session_owned_helper(strict_record, device="synth-lab", owner="sess-1", token=None, generation=None)
            )
            self.assertFalse(
                is_session_owned_helper(strict_record, device="synth-lab", owner="sess-1", token="bad", generation=gen)
            )
            # Foreign pid + pgid is NOT exempted even with owner string
            foreign_record = dict(strict_record, pid=999999, pgid=999999)
            self.assertFalse(
                is_session_owned_helper(foreign_record, device="synth-lab", owner="sess-1", token=tok, generation=gen)
            )

    def test_unresolved_workload_quarantines_and_bare_flock_release_does_not_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            with mock.patch("phonelab.lock._terminate_and_confirm_quiescence", return_value=False):
                with mock.patch("phonelab.lock._pgid_is_alive", return_value=True):
                    res = run_under_lock(
                        "synth-lab",
                        [sys.executable, "-c", "pass"],
                        owner="stuck-job",
                        lock_dir=lock_dir,
                        install_signal_handlers=False,
                    )
            self.assertFalse(res["ok"])
            self.assertTrue(res["quarantined"])
            self.assertEqual(res["quarantine_reason"], "unresolved_workload")

            # Verify exec.lock is completely free at the kernel level
            exec_path = lock_dir / ".synth-lab.exec.lock"
            fd = os.open(exec_path, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

            # Even though kernel lock is free, quarantine remains active and blocks acquisition
            st = lock_status("synth-lab", lock_dir=lock_dir)
            self.assertTrue(st["quarantined"])
            self.assertTrue(st["busy"])
            self.assertFalse(st["contended"])
            with self.assertRaises(LockError) as ctx:
                acquire_lock("synth-lab", owner="next-job", lock_dir=lock_dir)
            self.assertEqual(ctx.exception.reason, "quarantined")

            # Explicit reconcile clears quarantine and next acquire gets strictly incremented generation 2
            reconcile_lock("synth-lab", owner="op", reason="verified clean", lock_dir=lock_dir, pid_probe=lambda _p: False)
            next_lease = acquire_lock("synth-lab", owner="next-job", lock_dir=lock_dir)
            self.assertEqual(next_lease["generation"], 2)

    def test_personal_and_unlisted_devices_refuse_arbitrary_lock_run_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            pool = _write_pool(Path(tmp) / "pool.json")

            # Personal device rejected (exit 3)
            rc_p, out_p, _ = _run_cli(
                [
                    "lock",
                    "run",
                    "--device-key",
                    "synth-personal",
                    "--pool-config",
                    str(pool),
                    "--lock-dir",
                    str(lock_dir),
                    "--json",
                    "--",
                    sys.executable,
                    "-c",
                    "print('nope')",
                ]
            )
            self.assertEqual(rc_p, 3)
            p_payload = json.loads(out_p)
            self.assertEqual(p_payload["reason"], "role_forbidden")
            self.assertFalse(p_payload["retryable"])
            self.assertIn("next_action", p_payload)

            # Unlisted device defaults to personal and is rejected (exit 3)
            rc_u, out_u, _ = _run_cli(
                [
                    "lock",
                    "run",
                    "--device-key",
                    "unregistered-phone",
                    "--pool-config",
                    str(pool),
                    "--lock-dir",
                    str(lock_dir),
                    "--json",
                    "--",
                    sys.executable,
                    "-c",
                    "print('nope')",
                ]
            )
            self.assertEqual(rc_u, 3)
            self.assertEqual(json.loads(out_u)["reason"], "role_forbidden")

            # Explicit lab device allowed
            entry = assert_lab_role_for_exec(device_key="synth-lab", pool_config=pool)
            self.assertEqual(entry.role, "lab")
            rc_l, out_l, _ = _run_cli(
                [
                    "lock",
                    "run",
                    "--device-key",
                    "synth-lab",
                    "--pool-config",
                    str(pool),
                    "--lock-dir",
                    str(lock_dir),
                    "--json",
                    "--",
                    sys.executable,
                    "-c",
                    "print('allowed')",
                ]
            )
            self.assertEqual(rc_l, 0)
            l_payload = json.loads(out_l)
            self.assertTrue(l_payload["ok"])
            self.assertEqual(l_payload["device"], "synth-lab")

    def test_heartbeat_loss_terminates_child_and_quarantines(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            with mock.patch("phonelab.lock.renew_lock", side_effect=LockError("expired", reason="quarantined")):
                res = run_under_lock(
                    "synth-lab",
                    [sys.executable, "-c", "import time; time.sleep(10)"],
                    owner="hb-fail",
                    lock_dir=lock_dir,
                    ttl_s=1.0,
                    heartbeat_interval_s=0.05,
                    grace_s=0.2,
                    install_signal_handlers=False,
                )
            self.assertFalse(res["ok"])
            self.assertTrue(res["heartbeat_lost"])
            self.assertTrue(res["quiesced"])
            self.assertTrue(res["quarantined"])
            self.assertEqual(res["quarantine_reason"], "heartbeat_lost")
            self.assertEqual(res["exit_code"], 4)
            st = lock_status("synth-lab", lock_dir=lock_dir)
            self.assertTrue(st["quarantined"])
            self.assertEqual(st["quarantine_reason"], "heartbeat_lost")

    def test_lock_run_sigint_cancellation_exits_130_and_releases(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            pool = _write_pool(Path(tmp) / "pool.json")
            ready = Path(tmp) / "ready"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "phonelab",
                    "lock",
                    "run",
                    "--device-key",
                    "synth-lab",
                    "--pool-config",
                    str(pool),
                    "--lock-dir",
                    str(lock_dir),
                    "--grace-s",
                    "0.2",
                    "--json",
                    "--",
                    sys.executable,
                    "-c",
                    f"import time; __import__('pathlib').Path({str(ready)!r}).write_text('ok'); time.sleep(20)",
                ],
                cwd=str(REPO_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + 5.0
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready.exists())
            proc.send_signal(signal.SIGINT)
            stdout, stderr = proc.communicate(timeout=5.0)
            self.assertEqual(proc.returncode, 128 + signal.SIGINT, stderr)
            payload = json.loads(stdout)
            self.assertTrue(payload["cancelled"])
            self.assertTrue(payload["quiesced"])
            self.assertFalse(payload["quarantined"])
            self.assertFalse(lock_status("synth-lab", lock_dir=lock_dir)["locked"])

    def test_uiautomation_guard_serializes_across_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            events = Path(tmp) / "events.jsonl"
            worker_code = textwrap.dedent(
                f"""
                import json, sys, time
                from pathlib import Path
                from phonelab.lock import uiautomation_guard
                tag = sys.argv[1]
                ev = Path({str(events)!r})
                with uiautomation_guard("synth-lab", lock_dir={str(lock_dir)!r}, wait_timeout_s=5.0):
                    with ev.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({{"t": time.monotonic(), "ev": "enter", "tag": tag}}) + "\\n")
                    time.sleep(0.12)
                    with ev.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({{"t": time.monotonic(), "ev": "exit", "tag": tag}}) + "\\n")
                """
            )
            p1 = subprocess.Popen([sys.executable, "-c", worker_code, "p1"], cwd=str(REPO_ROOT))
            p2 = subprocess.Popen([sys.executable, "-c", worker_code, "p2"], cwd=str(REPO_ROOT))
            self.assertEqual(p1.wait(timeout=5.0), 0)
            self.assertEqual(p2.wait(timeout=5.0), 0)

            rows = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), 4)
            # First process must exit before second enters
            self.assertEqual([r["ev"] for r in rows], ["enter", "exit", "enter", "exit"])
            self.assertEqual(rows[0]["tag"], rows[1]["tag"])
            self.assertEqual(rows[2]["tag"], rows[3]["tag"])


if __name__ == "__main__":
    unittest.main()
