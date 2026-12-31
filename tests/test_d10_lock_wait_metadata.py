"""Unit and multi-process concurrency tests for D10 blocking lock-wait holder metadata."""
from __future__ import annotations

import contextlib
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from phonelab.__main__ import build_parser, main as cli_main
from phonelab.lock import (
    LockError,
    _build_holder_wait_metadata,
    _format_holder_wait_detail,
    _normalize_stage,
    _resolve_expected_finish_epoch,
    acquire_lock,
    device_guard,
    lock_status,
    release_lock,
    renew_lock,
    run_under_lock,
)
from phonelab.registry import TYPED_SPECS_BY_PATH, build_describe_payload, verify_typed_spec_parity

REPO_ROOT = Path(__file__).resolve().parent.parent


def setUpModule():
    # CLI subprocesses inherit this: never append to the live invocation log.
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"PHONELAB_METRICS_PATH": ""}))


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


def _write_pool(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "host": "local",
                "devices": [
                    {"alias": "synth-lab", "mode": "adb", "role": "lab", "codename": "synth-lab"},
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


class _FakeAdb:
    def __init__(self, lock_key: str = "synth-lab") -> None:
        self.lock_key = lock_key
        self.tag = lock_key
        self.model = "Synth Lab Phone"
        self.device_codename = lock_key
        self.hardware_id = "deadbeef"
        self.serial = "SYNTH_DEVICE_SERIAL_01"

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>")

    def shell(self, *args: str, timeout: float = 15) -> str:
        return ""


class StageAndEtaValidationTests(unittest.TestCase):
    def test_normalize_stage_strips_controls_collapses_redacts_and_truncates(self):
        self.assertIsNone(_normalize_stage(None))
        self.assertIsNone(_normalize_stage("   \n\t\r\x00\x1f  "))
        self.assertEqual(_normalize_stage("  bench\nstep\t\x003  "), "bench step 3")
        redacted = _normalize_stage("adb -s 192.0.2.55:5555 warmup")
        self.assertEqual(redacted, "adb -s <serial> warmup")
        long_stage = "x" * 200
        self.assertEqual(len(_normalize_stage(long_stage) or ""), 128)

    def test_invalid_eta_inputs_refused_with_exit_2_before_lock_mutation(self):
        now = 1_700_000_000.0
        for bad_eta in (-1, -0.01, float("nan"), float("inf"), float("-inf"), True, False, "10"):
            with self.assertRaises(LockError) as ctx:
                _resolve_expected_finish_epoch(now=now, eta_s=bad_eta)  # type: ignore[arg-type]
            self.assertEqual(ctx.exception.reason, "invalid_eta")
            self.assertEqual(ctx.exception.exit_code, 2)
            self.assertFalse(ctx.exception.retryable)

        for bad_epoch in (float("nan"), float("inf"), True, "1700000000"):
            with self.assertRaises(LockError) as ctx:
                _resolve_expected_finish_epoch(now=now, expected_finish_epoch=bad_epoch)  # type: ignore[arg-type]
            self.assertEqual(ctx.exception.reason, "invalid_eta")
            self.assertEqual(ctx.exception.exit_code, 2)

        with self.assertRaises(LockError) as ctx_iso:
            _resolve_expected_finish_epoch(now=now, expected_finish_at="not-a-timestamp")
        self.assertEqual(ctx_iso.exception.reason, "invalid_eta")
        self.assertEqual(ctx_iso.exception.exit_code, 2)
        self.assertIsNone(_resolve_expected_finish_epoch(now=now, expected_finish_at="   "))

        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            for bad_flag in ("-1", "nan", "inf"):
                rc, out, _ = _run_cli(
                    [
                        "lock",
                        "acquire",
                        "--device-key",
                        "synth-lab",
                        "--lock-dir",
                        str(lock_dir),
                        "--owner",
                        "agent-a",
                        f"--eta-s={bad_flag}",
                        "--json",
                    ]
                )
                self.assertEqual(rc, 2, out)
                payload = json.loads(out)
                self.assertEqual(payload["reason"], "invalid_eta")
                self.assertFalse(payload["retryable"])
            self.assertFalse(lock_status("synth-lab", lock_dir=lock_dir)["locked"])


class LockLifecycleStageEtaTests(unittest.TestCase):
    def test_acquire_renew_status_preserve_update_clear_and_redact(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            rc, out, _ = _run_cli(
                [
                    "lock",
                    "acquire",
                    "--device-key",
                    "synth-lab",
                    "--lock-dir",
                    str(lock_dir),
                    "--owner",
                    "runner-a",
                    "--workload",
                    "edgetpu",
                    "--stage",
                    "compile\nmodel\t192.0.2.88:5555",
                    "--eta-s",
                    "120",
                    "--ttl",
                    "600",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0, out)
            acq = json.loads(out)["lock"]
            self.assertEqual(acq["stage"], "compile model <serial>")
            self.assertNotIn("192.0.2.88:5555", out)
            self.assertIsNotNone(acq["expected_finish_at"])
            self.assertGreater(acq["expected_finish_epoch"], time.time() + 100.0)

            # Status includes additive holder wait metadata and non-JSON text appends stage + eta
            st_rc, st_out, _ = _run_cli(
                ["lock", "status", "--device-key", "synth-lab", "--lock-dir", str(lock_dir), "--json"]
            )
            self.assertEqual(st_rc, 0)
            st = json.loads(st_out)
            self.assertEqual(st["holder"]["owner"], "runner-a")
            self.assertEqual(st["holder"]["stage"], "compile model <serial>")
            self.assertEqual(st["holder"]["eta_source"], "expected_finish")
            self.assertGreater(st["holder"]["eta_s"], 100.0)
            self.assertEqual(st["holder"]["eta_overrun_s"], 0.0)
            self.assertIsNotNone(st["holder"]["suggested_wait_s"])

            txt_rc, txt_out, _ = _run_cli(
                ["lock", "status", "--device-key", "synth-lab", "--lock-dir", str(lock_dir)]
            )
            self.assertEqual(txt_rc, 0)
            self.assertIn("stage=compile model <serial>", txt_out)
            self.assertIn("eta=", txt_out)

            # Same-owner refresh and renew without stage/eta preserve existing values
            refreshed = acquire_lock("synth-lab", owner="runner-a", lock_dir=lock_dir, ttl_s=600)
            self.assertEqual(refreshed["stage"], "compile model <serial>")
            self.assertEqual(refreshed["expected_finish_at"], acq["expected_finish_at"])

            renewed = renew_lock("synth-lab", owner="runner-a", lock_dir=lock_dir, ttl_s=600)
            self.assertEqual(renewed["stage"], "compile model <serial>")
            self.assertEqual(renewed["expected_finish_at"], acq["expected_finish_at"])

            # Renew with new stage + eta updates them
            rc_r, out_r, _ = _run_cli(
                [
                    "lock",
                    "renew",
                    "--device-key",
                    "synth-lab",
                    "--lock-dir",
                    str(lock_dir),
                    "--owner",
                    "runner-a",
                    "--stage",
                    "eval-pass-2",
                    "--eta-s",
                    "45",
                    "--json",
                ]
            )
            self.assertEqual(rc_r, 0, out_r)
            upd = json.loads(out_r)["lock"]
            self.assertEqual(upd["stage"], "eval-pass-2")
            self.assertLess(upd["expected_finish_epoch"], acq["expected_finish_epoch"])

            # clear_eta=True removes expected_finish_* and falls back to lease_expiry
            cleared = renew_lock("synth-lab", owner="runner-a", lock_dir=lock_dir, clear_eta=True)
            self.assertEqual(cleared["stage"], "eval-pass-2")
            self.assertNotIn("expected_finish_at", cleared)
            self.assertNotIn("expected_finish_epoch", cleared)

            st_after = lock_status("synth-lab", lock_dir=lock_dir)
            self.assertEqual(st_after["holder"]["eta_source"], "lease_expiry")
            self.assertIsNone(st_after["holder"]["expected_finish_at"])
            self.assertGreater(st_after["holder"]["eta_s"], 0.0)

            release_lock("synth-lab", owner="runner-a", lock_dir=lock_dir)
            st_empty = lock_status("synth-lab", lock_dir=lock_dir)
            self.assertIsNone(st_empty["holder"])

    def test_overrun_eta_and_lease_expiry_fallback_and_secret_scrubbing(self):
        now = 1_700_000_100.0
        overrun_rec = {
            "owner": "holder-1",
            "workload": "gpu",
            "phase": "compute",
            "stage": "soak-final",
            "mode": "run",
            "generation": 4,
            "command": "adb -s SECRET999 shell bench",
            "adb_serial": "SECRET999",
            "lease_token": "raw-secret-token",
            "token": "raw-secret-token",
            "token_sha256": "deadbeef" * 8,
            "acquired_at": "2023-11-14T22:13:20Z",
            "acquired_at_epoch": now - 100.0,
            "heartbeat_at": "2023-11-14T22:14:50Z",
            "heartbeat_at_epoch": now - 10.0,
            "expires_at": "2023-11-14T22:18:20Z",
            "expires_at_epoch": now + 200.0,
            "expected_finish_at": "2023-11-14T22:14:55Z",
            "expected_finish_epoch": now - 5.0,
        }
        holder = _build_holder_wait_metadata(overrun_rec, now=now)
        self.assertIsNotNone(holder)
        assert holder is not None
        self.assertEqual(holder["eta_source"], "expected_finish")
        self.assertEqual(holder["eta_s"], 0.0)
        self.assertEqual(holder["eta_overrun_s"], 5.0)
        self.assertIsNone(holder["suggested_wait_s"])
        self.assertEqual(holder["heartbeat_age_s"], 10.0)
        dumped = json.dumps(holder)
        self.assertNotIn("SECRET999", dumped)
        self.assertNotIn("raw-secret-token", dumped)
        self.assertNotIn("token_sha256", dumped)
        self.assertNotIn("adb_serial", dumped)

        detail, next_action = _format_holder_wait_detail(holder)
        self.assertIn("overrun=5s", detail)
        self.assertIsNotNone(next_action)
        self.assertIn("5s past expected finish", next_action or "")
        self.assertIn("phonelab lock status", next_action or "")

        # eta_s == 0.0 live test and out-of-range finite eta_s rejection
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            with self.assertRaises(LockError) as overflow_ctx:
                acquire_lock("synth-lab", owner="bad-eta", lock_dir=lock_dir, eta_s=1e20, ttl_s=60.0)
            self.assertEqual((overflow_ctx.exception.reason, overflow_ctx.exception.exit_code), ("invalid_eta", 2))
            acquire_lock("synth-lab", owner="zero-eta", lock_dir=lock_dir, stage="finishing", eta_s=0.0, ttl_s=60.0)
            time.sleep(0.02)
            st = lock_status("synth-lab", lock_dir=lock_dir)
            self.assertEqual(st["holder"]["eta_source"], "expected_finish")
            self.assertEqual(st["holder"]["eta_s"], 0.0)
            self.assertGreater(st["holder"]["eta_overrun_s"], 0.0)
            self.assertIsNone(st["holder"]["suggested_wait_s"])
            txt_rc, txt_out, _ = _run_cli(
                ["lock", "status", "--device-key", "synth-lab", "--lock-dir", str(lock_dir)]
            )
            self.assertEqual(txt_rc, 0)
            self.assertIn("overrun=", txt_out)


class ConcurrentFlockAndContentionTests(unittest.TestCase):
    def test_concurrent_flock_wait_timeout_surfaces_holder_metadata_across_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            pool = _write_pool(Path(tmp) / "pool.json")
            ready_file = Path(tmp) / "ready"
            stop_file = Path(tmp) / "stop"
            holder_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    textwrap.dedent(
                        f"""
                        import sys, time
                        from pathlib import Path
                        from phonelab.lock import run_under_lock
                        child_code = (
                            "import time; from pathlib import Path; "
                            f"Path({str(ready_file)!r}).write_text('ok'); "
                            f"end = time.monotonic() + 5.0\\n"
                            f"while not Path({str(stop_file)!r}).exists() and time.monotonic() < end: time.sleep(0.02)"
                        )
                        run_under_lock(
                            "synth-lab",
                            [sys.executable, "-c", child_code],
                            owner="holder-proc",
                            lock_dir={str(lock_dir)!r},
                            workload="edgetpu",
                            stage="bench-slot-3",
                            eta_s=120.0,
                            ttl_s=30.0,
                            wait_timeout_s=0.0,
                            install_signal_handlers=True,
                        )
                        """
                    ),
                ],
                cwd=str(REPO_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 5.0
                while not ready_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready_file.exists(), "holder did not start in time")
                # Wait briefly until lock metadata JSON is written with stage
                meta_deadline = time.monotonic() + 3.0
                while time.monotonic() < meta_deadline:
                    st = lock_status("synth-lab", lock_dir=lock_dir)
                    if st.get("holder") and st["holder"].get("stage") == "bench-slot-3":
                        break
                    time.sleep(0.02)

                # 1. Contending `lock run --wait-timeout 0.15 --json`
                rc_run, out_run, _ = _run_cli(
                    [
                        "lock",
                        "run",
                        "--device-key",
                        "synth-lab",
                        "--pool-config",
                        str(pool),
                        "--lock-dir",
                        str(lock_dir),
                        "--wait-timeout",
                        "0.15",
                        "--json",
                        "--",
                        sys.executable,
                        "-c",
                        "pass",
                    ]
                )
                self.assertEqual(rc_run, 4, out_run)
                p_run = json.loads(out_run)
                self.assertEqual(p_run["reason"], "timeout")
                self.assertTrue(p_run["retryable"])
                self.assertGreaterEqual(p_run["waited_ms"], 100)
                self.assertTrue(p_run.get("next_action"))
                self.assertEqual(p_run["holder"]["owner"], "holder-proc")
                self.assertEqual(p_run["holder"]["stage"], "bench-slot-3")
                self.assertEqual(p_run["holder"]["eta_source"], "expected_finish")
                self.assertIsNotNone(p_run["holder"]["expected_finish_at"])
                self.assertGreater(p_run["holder"]["eta_s"], 0.0)
                self.assertNotIn("lease_token", out_run)
                self.assertNotIn("token_sha256", out_run)

                # 2. Contending `lock acquire --wait-timeout 0.15 --json`
                rc_acq, out_acq, _ = _run_cli(
                    [
                        "lock",
                        "acquire",
                        "--device-key",
                        "synth-lab",
                        "--lock-dir",
                        str(lock_dir),
                        "--owner",
                        "contender-acq",
                        "--wait-timeout",
                        "0.15",
                        "--json",
                    ]
                )
                self.assertEqual(rc_acq, 4, out_acq)
                p_acq = json.loads(out_acq)
                self.assertEqual(p_acq["reason"], "timeout")
                self.assertGreaterEqual(p_acq["waited_ms"], 100)
                self.assertTrue(p_acq.get("next_action"))
                self.assertEqual(p_acq["holder"]["stage"], "bench-slot-3")
                self.assertEqual(p_acq["holder"]["eta_source"], "expected_finish")
                self.assertIsNotNone(p_acq["holder"]["expected_finish_at"])
                self.assertGreater(p_acq["holder"]["eta_s"], 0.0)
                self.assertNotIn("lease_token", out_acq)
                self.assertNotIn("token_sha256", out_acq)

                # 3. Contending `device_guard(wait_timeout_s=0.15)`
                adb = _FakeAdb(lock_key="synth-lab")
                with self.assertRaises(LockError) as ctx_g:
                    with device_guard(adb, owner="contender-guard", lock_dir=lock_dir, wait_timeout_s=0.15):
                        pass
                self.assertEqual(ctx_g.exception.exit_code, 4)
                self.assertEqual(ctx_g.exception.reason, "timeout")
                self.assertIsNotNone(ctx_g.exception.waited_ms)
                self.assertGreaterEqual(ctx_g.exception.waited_ms or 0, 100)
                self.assertTrue(ctx_g.exception.next_action)
                self.assertIsNotNone(ctx_g.exception.holder)
                assert ctx_g.exception.holder is not None
                self.assertEqual(ctx_g.exception.holder["stage"], "bench-slot-3")
                self.assertEqual(ctx_g.exception.holder["eta_source"], "expected_finish")
                self.assertGreater(ctx_g.exception.holder["eta_s"], 0.0)
                self.assertNotIn(adb.serial, json.dumps(ctx_g.exception.holder))
            finally:
                stop_file.write_text("done", encoding="utf-8")
                holder_proc.communicate(timeout=5.0)

    def test_persistent_lock_contention_on_run_and_device_guard_attaches_holder(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            acquire_lock(
                "synth-lab",
                owner="persistent-holder",
                lock_dir=lock_dir,
                workload="gpu",
                stage="manual-soak",
                eta_s=90.0,
                ttl_s=300.0,
            )

            # run_under_lock persistent-lock timeout
            with self.assertRaises(LockError) as ctx_run:
                run_under_lock(
                    "synth-lab",
                    [sys.executable, "-c", "pass"],
                    owner="waiter-run",
                    lock_dir=lock_dir,
                    wait_timeout_s=0.15,
                    install_signal_handlers=False,
                )
            self.assertEqual(ctx_run.exception.reason, "timeout")
            self.assertGreaterEqual(ctx_run.exception.waited_ms or 0, 100)
            self.assertEqual(ctx_run.exception.holder["owner"], "persistent-holder")
            self.assertEqual(ctx_run.exception.holder["stage"], "manual-soak")
            self.assertEqual(ctx_run.exception.holder["eta_source"], "expected_finish")
            self.assertTrue(ctx_run.exception.next_action)

            # device_guard persistent-lock immediate locked
            adb = _FakeAdb(lock_key="synth-lab")
            with self.assertRaises(LockError) as ctx_guard:
                with device_guard(adb, owner="waiter-guard", lock_dir=lock_dir):
                    pass
            self.assertEqual(ctx_guard.exception.reason, "locked")
            self.assertEqual(ctx_guard.exception.holder["owner"], "persistent-holder")
            self.assertEqual(ctx_guard.exception.holder["stage"], "manual-soak")
            self.assertTrue(ctx_guard.exception.next_action)

    def test_heartbeat_renewal_inside_run_under_lock_preserves_stage_and_expected_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            snap_file = Path(tmp) / "snapshot.json"
            child_code = textwrap.dedent(
                f"""
                import json, time
                from pathlib import Path
                from phonelab.lock import lock_status
                time.sleep(0.35)
                st = lock_status("synth-lab", lock_dir={str(lock_dir)!r})
                Path({str(snap_file)!r}).write_text(json.dumps(st))
                """
            )
            res = run_under_lock(
                "synth-lab",
                [sys.executable, "-c", child_code],
                owner="hb-stage-owner",
                lock_dir=lock_dir,
                ttl_s=2.0,
                heartbeat_interval_s=0.08,
                stage="long-bench-stage",
                eta_s=300.0,
                install_signal_handlers=False,
            )
            self.assertTrue(res["ok"])
            self.assertGreaterEqual(res["heartbeat_count"], 1)
            snap = json.loads(snap_file.read_text(encoding="utf-8"))
            self.assertGreaterEqual(snap["lock"]["heartbeat_seq"], 1)
            self.assertEqual(snap["lock"]["stage"], "long-bench-stage")
            self.assertEqual(snap["holder"]["stage"], "long-bench-stage")
            self.assertEqual(snap["holder"]["eta_source"], "expected_finish")
            self.assertIsNotNone(snap["holder"]["expected_finish_at"])
            self.assertGreater(snap["holder"]["eta_s"], 250.0)


class RegistryParityTests(unittest.TestCase):
    def test_parity_and_command_count_unchanged_and_flags_scoped_to_three_lock_commands(self):
        parser = build_parser(raise_on_error=True)
        self.assertEqual(verify_typed_spec_parity(parser), [])
        describe = build_describe_payload(parser)
        self.assertEqual(describe["command_count"], 48)

        with_stage_eta = {
            path
            for path, spec in TYPED_SPECS_BY_PATH.items()
            if any(a.dest in ("stage", "eta_s") for a in spec.args)
        }
        self.assertEqual(with_stage_eta, {("lock", "acquire"), ("lock", "renew"), ("lock", "run")})
        for path in with_stage_eta:
            dests = {a.dest: a for a in TYPED_SPECS_BY_PATH[path].args}
            self.assertEqual(dests["stage"].flags, ("--stage",))
            self.assertEqual(dests["stage"].kind, "str")
            self.assertEqual(dests["eta_s"].flags, ("--eta-s",))
            self.assertEqual(dests["eta_s"].kind, "float")


if __name__ == "__main__":
    unittest.main()
