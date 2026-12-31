"""Offline unit tests for D9 lease-scoped incremental LogcatDrain and failure taxonomy classification."""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from phonelab.__main__ import main as cli_main
from phonelab.adb import AdbError
from phonelab.faults import (
    LogcatDrain,
    capture_fault_snapshot,
    classify_fault_diff,
    diff_fault_snapshots,
    lease_logcat_drain,
)
from phonelab.handoff import (
    FAILURE_CAPTURE_FAILURE,
    FAILURE_SUSPECTED_DRIVER_FAULT,
)
from phonelab.lock import (
    ENV_LEASE_DEVICE,
    ENV_LEASE_GENERATION,
    ENV_LEASE_OWNER,
    _pgid_is_alive,
)

FAKE_SERIAL = "9Z8Y7X6W5V4U"
FAKE_LAN = "198.51.100.77:5555"

SYNTH_DRAIN_SIG = {
    "schema": "phonelab.fault-signatures.v1",
    "version": "1.0.0",
    "domain": "synthcore",
    "signatures": [
        {
            "id": "synth_drain_hang",
            "source": "logcat",
            "pattern": r"SynthCore:\s+ring\s+\d+\s+wedged",
            "severity": "error",
        }
    ],
}


def _ts_line(offset_s: float, msg: str, *, tag: str = "SynthApp", level: str = "I") -> str:
    at = dt.datetime(2026, 12, 13, 12, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=offset_s)
    return f"{at:%Y-%m-%d %H:%M:%S}.{at.microsecond // 1000:03d} +0000  1000  1001 {level} {tag}: {msg}"


def _clock_str(offset_s: int) -> str:
    return str(int(dt.datetime(2026, 12, 13, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp()) + offset_s)


class _PipeCollector:
    """In-memory fake subprocess backed by real OS pipes for deterministic streaming tests."""

    def __init__(self, *, pid: int = 0) -> None:
        self.pid = pid
        self.returncode: int | None = None
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        self.stdout = os.fdopen(out_r, "rb", buffering=0)
        self._out_w = os.fdopen(out_w, "wb", buffering=0)
        self.stderr = os.fdopen(err_r, "rb", buffering=0)
        self._err_w = os.fdopen(err_w, "wb", buffering=0)
        self.stdin = None
        self._closed = False
        self._io_lock = threading.Lock()

    def write_stdout(self, text: str) -> None:
        with self._io_lock:
            if not self._closed:
                self._out_w.write(text.encode("utf-8"))
                self._out_w.flush()

    def write_stderr(self, text: str) -> None:
        with self._io_lock:
            if not self._closed:
                self._err_w.write(text.encode("utf-8"))
                self._err_w.flush()

    def crash(self, code: int = 1) -> None:
        self.returncode = code
        self._close_writers()

    def _close_writers(self) -> None:
        with self._io_lock:
            if self._closed:
                return
            self._closed = True
            for fh in (self._out_w, self._err_w):
                try:
                    fh.close()
                except OSError:
                    pass

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        if self.returncode is None:
            self.returncode = -signal.SIGTERM
        self._close_writers()

    def kill(self) -> None:
        if self.returncode is None:
            self.returncode = -signal.SIGKILL
        self._close_writers()

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        self._close_writers()
        return self.returncode


class _FakeDrainAdb:
    """Minimal offline ADB stub supporting `_prefix`, `date +%s`, `logcat -d`, and `log` sync markers."""

    def __init__(
        self,
        *,
        collector: _PipeCollector | None = None,
        before_logcat: str = "",
        start_clock: int = 0,
        end_clock: int = 30,
        sync_supported: bool = True,
        emit_start_marker: bool = True,
        emit_end_marker: bool = True,
        marker_ts_offset_s: float = 0.0,
    ) -> None:
        self.serial = FAKE_SERIAL
        self.model = "Test Phone"
        self.tag = "test-phone"
        self.collector = collector
        self.before_logcat = before_logcat
        self.clocks = [_clock_str(start_clock), _clock_str(end_clock)]
        self.sync_supported = sync_supported
        self.emit_start_marker = emit_start_marker
        self.emit_end_marker = emit_end_marker
        self.marker_ts_offset_s = marker_ts_offset_s
        self.shell_calls: list[tuple[str, ...]] = []

    def _prefix(self) -> list[str]:
        return ["adb", "-s", self.serial]

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>")

    def shell(self, *args: str, timeout: float = 15) -> str:
        self.shell_calls.append(args)
        if args == ("date", "+%s"):
            val = self.clocks.pop(0) if self.clocks else _clock_str(30)
            return val + "\n"
        if args[:2] == ("logcat", "-d"):
            return self.before_logcat
        if args[:2] == ("dumpsys", "dropbox"):
            return "Drop box contents: 0 entries\n"
        if args[:2] == ("cat", "/proc/sys/kernel/random/boot_id"):
            return "boot-uuid-1\n"
        if len(args) == 1 and "/dev/kmsg" in args[0]:
            raise AdbError("Permission denied")
        if args == ("dmesg",):
            return "dmesg: klogctl: Operation not permitted\n"
        if args[:2] == ("cat", "/proc/pvr/gpu00/debug_dump"):
            raise AdbError("Permission denied")
        if args[:3] == ("log", "-t", "phonelab.drain"):
            if not self.sync_supported:
                raise AdbError("log binary missing")
            msg = args[3]
            if self.collector is not None:
                if msg.startswith("START:") and self.emit_start_marker:
                    self.collector.write_stdout(
                        _ts_line(self.marker_ts_offset_s, msg, tag="phonelab.drain") + "\n"
                    )
                elif msg.startswith("END:") and self.emit_end_marker:
                    self.collector.write_stdout(
                        _ts_line(self.marker_ts_offset_s + 5.0, msg, tag="phonelab.drain") + "\n"
                    )
            return ""
        if "run_ok" in " ".join(args):
            return "ok\n"
        return ""


def _wait_until(predicate, *, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class LogcatDrainCoreTests(unittest.TestCase):
    def test_continuous_drain_across_simulated_rollover_is_clean(self):
        base_lines = [
            "--------- beginning of main",
            _ts_line(-60.0, "warmup"),
            _ts_line(-1.0, "ready"),
        ]
        before_adb = _FakeDrainAdb(before_logcat="\n".join(base_lines) + "\n", start_clock=0)
        before = capture_fault_snapshot(before_adb, logcat_lines=None)

        collector = _PipeCollector()
        adb = _FakeDrainAdb(collector=collector, start_clock=0, end_clock=600)

        with mock.patch("phonelab.faults._MAX_LOGCAT_LINES", 200):
            with lease_logcat_drain(
                adb,
                popen_factory=lambda *a, **kw: collector,
                start_timeout_s=1.0,
                flush_timeout_s=1.0,
                stop_grace_s=0.2,
            ) as drain:
                collector.write_stdout("\n".join(base_lines) + "\n")
                for i in range(450):
                    collector.write_stdout(_ts_line(1.0 + i, f"frame {i}") + "\n")
                self.assertTrue(_wait_until(lambda: drain.snapshot_section()["lines_scanned"] >= 452))
                after = capture_fault_snapshot(adb, logcat_drain=drain)

        sec = after["logcat"]
        self.assertEqual(sec["mode"], "incremental_drain")
        self.assertTrue(sec["readable"])
        self.assertTrue(sec["teardown_quiesced"])
        self.assertTrue(sec["sync_markers_verified"])
        self.assertTrue(sec["continuity_ok"])
        self.assertFalse(sec["gap_detected"])
        self.assertEqual(sec["lines_retained"], 200)
        self.assertGreater(sec["lines_dropped"], 0)
        self.assertIsNotNone(drain.out_dir)
        self.assertFalse(drain.out_dir.exists())

        diff = diff_fault_snapshots(before, after)
        self.assertEqual(diff["status"], "CLEAN")
        self.assertTrue(diff["clean"])
        self.assertTrue(diff["evidence_valid"])
        self.assertFalse(diff["invalid_evidence"])
        self.assertEqual(diff["outcome_kind"], "clean")
        self.assertIsNone(diff["failure_outcome"])
        self.assertIsNone(diff["logcat"]["gap_reason"])

    def test_rotation_byte_cap_permissions_symlink_env_filter_and_signature_preservation(self):
        base_lines = [
            "--------- beginning of main",
            _ts_line(-10.0, "warmup"),
        ]
        before = capture_fault_snapshot(
            _FakeDrainAdb(before_logcat="\n".join(base_lines) + "\n", start_clock=0),
            logcat_lines=None,
        )

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "drain-out"
            collector = _PipeCollector()
            adb = _FakeDrainAdb(collector=collector, start_clock=0, end_clock=200)

            with mock.patch("phonelab.faults._MAX_LOGCAT_LINES", 20):
                drain = LogcatDrain(
                    adb,
                    out_dir=out_dir,
                    max_bytes=512,
                    max_segments=2,
                    signatures=[SYNTH_DRAIN_SIG],
                    popen_factory=lambda *a, **kw: collector,
                    start_timeout_s=1.0,
                    flush_timeout_s=1.0,
                    stop_grace_s=0.2,
                )
                drain.start()
                try:
                    collector.write_stdout("\n".join(base_lines) + "\n")
                    # Early fault + signature hit + secret serial & RFC-5737 LAN endpoint + env dump + oversized line
                    collector.write_stdout(
                        _ts_line(1.0, f"ring 2 wedged on {FAKE_SERIAL} at {FAKE_LAN}", tag="SynthCore") + "\n"
                    )
                    collector.write_stdout(
                        _ts_line(1.5, "SYNTH_API_TOKEN=secret-val gpu error=0") + "\n"
                    )
                    collector.write_stdout(
                        _ts_line(1.6, "env: SYNTH_GPU_DEBUG=error PATH=/system/bin LANG=en") + "\n"
                    )
                    collector.write_stdout(
                        _ts_line(2.0, "OVERSIZED_" + ("X" * 900)) + "\n"
                    )
                    for i in range(40):
                        collector.write_stdout(_ts_line(3.0 + i, f"ordinary line {i} padding") + "\n")
                    self.assertTrue(_wait_until(lambda: drain.snapshot_section()["lines_scanned"] >= 43))
                finally:
                    after = capture_fault_snapshot(adb, logcat_drain=drain, signatures=[SYNTH_DRAIN_SIG])

            # Caller-supplied out_dir is preserved and strictly bounded <= max_bytes with 0o600 files
            self.assertTrue(out_dir.is_dir())
            seg_files = sorted(out_dir.iterdir())
            self.assertGreaterEqual(len(seg_files), 1)
            total_disk_bytes = sum(p.stat().st_size for p in seg_files)
            self.assertLessEqual(total_disk_bytes, 512)
            for p in seg_files:
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
                content = p.read_text(encoding="utf-8")
                self.assertNotIn(FAKE_SERIAL, content)
                self.assertNotIn(FAKE_LAN, content)
                self.assertNotIn("SYNTH_API_TOKEN", content)

            sec = after["logcat"]
            self.assertGreater(sec["rotations"], 0)
            self.assertLessEqual(sec["bytes_retained"], 512)
            self.assertGreater(sec["bytes_written"], 512)
            self.assertEqual(sec["env_lines_excluded"], 2)

            # Online signature match survived both file rotation and deque eviction
            diff = diff_fault_snapshots(before, after, signatures=[SYNTH_DRAIN_SIG])
            self.assertEqual(diff["status"], "FAULTS_DETECTED")
            self.assertFalse(diff["clean"])
            self.assertTrue(diff["evidence_valid"])
            self.assertFalse(diff["invalid_evidence"])
            self.assertEqual(diff["outcome_kind"], "device_fault")
            self.assertEqual(diff["signature_matches"]["counts_by_id"], {"synth_drain_hang": 1})
            fo = diff["failure_outcome"]
            self.assertIsNotNone(fo)
            self.assertEqual(fo["failure_class"], FAILURE_SUSPECTED_DRIVER_FAULT)
            self.assertTrue(fo["driver_causation_allowed"])
            self.assertNotIn(FAKE_SERIAL, json.dumps(diff))
            self.assertNotIn(FAKE_LAN, json.dumps(diff))

    def test_symlink_out_dir_and_segment_files_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            real_dir = tmp_p / "real"
            real_dir.mkdir()
            sym_dir = tmp_p / "sym_dir"
            sym_dir.symlink_to(real_dir)

            with self.assertRaises(Exception):
                LogcatDrain(_FakeDrainAdb(), out_dir=sym_dir)

            seg_dir = tmp_p / "seg_dir"
            seg_dir.mkdir()
            target_file = tmp_p / "target.txt"
            target_file.write_text("do not overwrite\n", encoding="utf-8")
            (seg_dir / "logcat-drain.log").symlink_to(target_file)

            drain = LogcatDrain(
                _FakeDrainAdb(),
                out_dir=seg_dir,
                use_sync_markers=False,
                popen_factory=lambda *a, **kw: _PipeCollector(),
            )
            with self.assertRaises(Exception):
                drain.start()
            self.assertEqual(target_file.read_text(encoding="utf-8"), "do not overwrite\n")

    def test_sync_marker_excluded_from_faults_and_oldest_ts_spoofing(self):
        base_lines = [
            "--------- beginning of main",
            _ts_line(-10.0, "warmup"),
        ]
        before = capture_fault_snapshot(
            _FakeDrainAdb(before_logcat="\n".join(base_lines) + "\n", start_clock=0),
            logcat_lines=None,
        )
        collector = _PipeCollector()
        # Marker timestamp is -999s (earlier than before) and payload contains a fault keyword to test exclusion
        adb = _FakeDrainAdb(collector=collector, start_clock=0, end_clock=20, marker_ts_offset_s=-999.0)

        with lease_logcat_drain(
            adb,
            popen_factory=lambda *a, **kw: collector,
            start_timeout_s=1.0,
            flush_timeout_s=1.0,
            stop_grace_s=0.2,
        ) as drain:
            collector.write_stdout("--------- beginning of main\n")
            # Even if a marker arrives right after buffer header, it must not spoof oldest buffer ts
            collector.write_stdout(
                _ts_line(-999.0, f"FATAL EXCEPTION START:{drain.drain_id}", tag="phonelab.drain") + "\n"
            )
            # Actual oldest real line in main is at +5s (> before's clock 0s -> rolled_over!)
            collector.write_stdout(_ts_line(5.0, "real line after gap") + "\n")
            self.assertTrue(_wait_until(lambda: drain.snapshot_section()["lines_scanned"] >= 1))
            after = capture_fault_snapshot(adb, logcat_drain=drain)

        self.assertEqual(after["logcat"]["total_matches"], 0)
        diff = diff_fault_snapshots(before, after)
        self.assertEqual(diff["status"], "GAP_DETECTED")
        self.assertEqual(diff["logcat"]["gap_reason"], "rolled_over")

    def test_sync_marker_fallback_when_adb_log_unavailable(self):
        base_lines = [
            "--------- beginning of main",
            _ts_line(-5.0, "ready"),
        ]
        before = capture_fault_snapshot(
            _FakeDrainAdb(before_logcat="\n".join(base_lines) + "\n", start_clock=0),
            logcat_lines=None,
        )
        collector = _PipeCollector()
        adb = _FakeDrainAdb(collector=collector, start_clock=0, end_clock=15, sync_supported=False)
        with lease_logcat_drain(
            adb,
            popen_factory=lambda *a, **kw: collector,
            start_timeout_s=0.5,
            flush_timeout_s=0.5,
            stop_grace_s=0.2,
        ) as drain:
            collector.write_stdout("\n".join(base_lines) + "\n")
            collector.write_stdout(_ts_line(2.0, "normal event") + "\n")
            self.assertTrue(_wait_until(lambda: drain.snapshot_section()["lines_scanned"] >= 2))
            after = capture_fault_snapshot(adb, logcat_drain=drain)

        self.assertFalse(after["logcat"]["sync_markers_verified"])
        self.assertFalse(after["logcat"]["gap_detected"])
        diff = diff_fault_snapshots(before, after)
        self.assertEqual(diff["status"], "CLEAN")
        self.assertTrue(diff["evidence_valid"])


class ProcessGroupTeardownAndLeaseWatchdogTests(unittest.TestCase):
    def _spawn_with_grandchild(self, pid_file: Path):
        script = (
            "import os, pathlib, signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(f'{{os.getpid()}},{{child.pid}}', encoding='utf-8')\n"
            "print('--------- beginning of main', flush=True)\n"
            "print('2026-12-13 12:00:00.000 +0000  1000  1001 I SynthApp: ready', flush=True)\n"
            "while True:\n"
            "    time.sleep(1)\n"
        )

        def factory(_cmd, **kwargs):
            return subprocess.Popen([sys.executable, "-c", script], **kwargs)

        return factory

    def _assert_pids_dead(self, pids: list[int]) -> None:
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_real_process_group_kills_child_and_grandchild_on_normal_and_exception_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Normal exit
            pid_file = Path(tmp) / "pids1.txt"
            adb = _FakeDrainAdb(sync_supported=False, start_clock=0, end_clock=10)
            with lease_logcat_drain(
                adb,
                use_sync_markers=False,
                stop_grace_s=0.1,
                popen_factory=self._spawn_with_grandchild(pid_file),
            ) as drain:
                self.assertTrue(_wait_until(lambda: pid_file.exists() and drain.snapshot_section()["lines_scanned"] >= 1))
                pids1 = [int(x) for x in pid_file.read_text(encoding="utf-8").split(",")]
                pgid1 = pids1[0]
                self.assertTrue(_pgid_is_alive(pgid1))

            self.assertFalse(_pgid_is_alive(pgid1))
            self._assert_pids_dead(pids1)
            self.assertTrue(drain.snapshot_section()["teardown_quiesced"])

            # 2. Exception exit inside context manager
            pid_file2 = Path(tmp) / "pids2.txt"
            drain2 = LogcatDrain(
                _FakeDrainAdb(sync_supported=False, start_clock=0, end_clock=10),
                use_sync_markers=False,
                stop_grace_s=0.1,
                popen_factory=self._spawn_with_grandchild(pid_file2),
            )
            with self.assertRaises(RuntimeError):
                with drain2:
                    self.assertTrue(
                        _wait_until(lambda: pid_file2.exists() and drain2.snapshot_section()["lines_scanned"] >= 1)
                    )
                    pids2 = [int(x) for x in pid_file2.read_text(encoding="utf-8").split(",")]
                    pgid2 = pids2[0]
                    raise RuntimeError("workload boom")

            self.assertFalse(_pgid_is_alive(pgid2))
            self._assert_pids_dead(pids2)
            self.assertTrue(drain2.snapshot_section()["teardown_quiesced"])

    def test_lease_loss_disappeared_and_generation_increment_self_terminate(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lock_dir.mkdir(mode=0o700)
            dev_key = "synth-phone"
            meta_path = lock_dir / f"{dev_key}.json"

            # Case A: Lease file deleted mid-drain
            meta_path.write_text(json.dumps({"device": dev_key, "generation": 4, "owner": "op"}), encoding="utf-8")
            pid_file_a = Path(tmp) / "pids_a.txt"
            drain_a = LogcatDrain(
                _FakeDrainAdb(sync_supported=False, start_clock=0, end_clock=10),
                lease={"device": dev_key, "generation": 4, "owner": "op", "lock_dir": str(lock_dir)},
                use_sync_markers=False,
                stop_grace_s=0.1,
                lease_check_interval_s=0.05,
                popen_factory=self._spawn_with_grandchild(pid_file_a),
            )
            drain_a.start()
            try:
                self.assertTrue(_wait_until(lambda: pid_file_a.exists() and drain_a.snapshot_section()["lines_scanned"] >= 1))
                pids_a = [int(x) for x in pid_file_a.read_text(encoding="utf-8").split(",")]
                meta_path.unlink()
                self.assertTrue(_wait_until(lambda: not _pgid_is_alive(pids_a[0]), timeout_s=3.0))
                self._assert_pids_dead(pids_a)
            finally:
                drain_a.stop()
            sec_a = drain_a.snapshot_section()
            self.assertTrue(sec_a["gap_detected"])
            self.assertEqual(sec_a["gap_reason"], "lease_lost")
            self.assertTrue(sec_a["teardown_quiesced"])

            # Case B: Generation incremented mid-drain via env fallback (no explicit lease arg)
            meta_path.write_text(json.dumps({"device": dev_key, "generation": 7, "owner": "op2"}), encoding="utf-8")
            pid_file_b = Path(tmp) / "pids_b.txt"
            env_patch = {
                ENV_LEASE_DEVICE: dev_key,
                ENV_LEASE_GENERATION: "7",
                ENV_LEASE_OWNER: "op2",
                "PHONELAB_LOCK_DIR": str(lock_dir),
            }
            with mock.patch.dict(os.environ, env_patch):
                drain_b = LogcatDrain(
                    _FakeDrainAdb(sync_supported=False, start_clock=0, end_clock=10),
                    use_sync_markers=False,
                    stop_grace_s=0.1,
                    lease_check_interval_s=0.05,
                    popen_factory=self._spawn_with_grandchild(pid_file_b),
                )
            drain_b.start()
            try:
                self.assertTrue(_wait_until(lambda: pid_file_b.exists() and drain_b.snapshot_section()["lines_scanned"] >= 1))
                pids_b = [int(x) for x in pid_file_b.read_text(encoding="utf-8").split(",")]
                meta_path.write_text(json.dumps({"device": dev_key, "generation": 8, "owner": "other"}), encoding="utf-8")
                self.assertTrue(_wait_until(lambda: not _pgid_is_alive(pids_b[0]), timeout_s=3.0))
                self._assert_pids_dead(pids_b)
            finally:
                drain_b.stop()
            sec_b = drain_b.snapshot_section()
            self.assertTrue(sec_b["gap_detected"])
            self.assertEqual(sec_b["gap_reason"], "lease_lost")
            self.assertEqual(sec_b["lease_generation"], 7)
            self.assertEqual(sec_b["lease_owner"], "op2")


class FailClosedGapAndClassificationTests(unittest.TestCase):
    def _before_snap(self) -> dict:
        base = ["--------- beginning of main", _ts_line(-10.0, "warmup")]
        return capture_fault_snapshot(
            _FakeDrainAdb(before_logcat="\n".join(base) + "\n", start_clock=0),
            logcat_lines=None,
        )

    def _assert_invalid_evidence_gap(self, diff: dict, expected_reason: str) -> None:
        self.assertEqual(diff["status"], "GAP_DETECTED")
        self.assertFalse(diff["clean"])
        self.assertTrue(diff["gap_detected"])
        self.assertFalse(diff["evidence_valid"])
        self.assertTrue(diff["invalid_evidence"])
        self.assertEqual(diff["outcome_kind"], "invalid_evidence")
        self.assertEqual(diff["logcat"]["gap_reason"], expected_reason)
        fo = diff["failure_outcome"]
        self.assertIsNotNone(fo)
        self.assertEqual(fo["failure_class"], FAILURE_CAPTURE_FAILURE)
        self.assertFalse(fo["driver_causation_allowed"])
        self.assertEqual(fo["details"]["outcome_kind"], "invalid_evidence")
        self.assertFalse(fo["details"]["evidence_valid"])
        self.assertIn(expected_reason, fo["reason"])

    def test_premature_crash_and_stderr_eof_and_stdout_overflow_and_restart(self):
        before = self._before_snap()

        # 1. Premature collector crash -> stream_interrupted
        c1 = _PipeCollector()
        adb1 = _FakeDrainAdb(collector=c1, start_clock=0, end_clock=10, sync_supported=False)
        d1 = LogcatDrain(adb1, use_sync_markers=False, popen_factory=lambda *a, **kw: c1, stop_grace_s=0.1)
        d1.start()
        c1.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "ok") + "\n")
        self.assertTrue(_wait_until(lambda: d1.snapshot_section()["lines_scanned"] >= 1))
        c1.crash(code=1)
        after1 = capture_fault_snapshot(adb1, logcat_drain=d1)
        self._assert_invalid_evidence_gap(diff_fault_snapshots(before, after1), "stream_interrupted")

        # 2. Stderr overflow/EOF -> stream_eof
        c2 = _PipeCollector()
        adb2 = _FakeDrainAdb(collector=c2, start_clock=0, end_clock=10, sync_supported=False)
        d2 = LogcatDrain(adb2, use_sync_markers=False, popen_factory=lambda *a, **kw: c2, stop_grace_s=0.1)
        d2.start()
        c2.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "ok") + "\n")
        c2.write_stderr("logcat: read failure: Connection reset\n")
        self.assertTrue(_wait_until(lambda: d2.snapshot_section()["gap_detected"]))
        after2 = capture_fault_snapshot(adb2, logcat_drain=d2)
        self._assert_invalid_evidence_gap(diff_fault_snapshots(before, after2), "stream_eof")

        # 3. Stdout overflow -> stream_overflow
        c3 = _PipeCollector()
        adb3 = _FakeDrainAdb(collector=c3, start_clock=0, end_clock=10, sync_supported=False)
        d3 = LogcatDrain(adb3, use_sync_markers=False, popen_factory=lambda *a, **kw: c3, stop_grace_s=0.1)
        d3.start()
        c3.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "ok") + "\n")
        c3.write_stdout(_ts_line(1.0, "dropped 128 log entries") + "\n")
        self.assertTrue(_wait_until(lambda: d3.snapshot_section()["gap_detected"]))
        after3 = capture_fault_snapshot(adb3, logcat_drain=d3)
        self._assert_invalid_evidence_gap(diff_fault_snapshots(before, after3), "stream_overflow")

        # 4. Mid-stream buffer restart -> stream_restarted
        c4 = _PipeCollector()
        adb4 = _FakeDrainAdb(collector=c4, start_clock=0, end_clock=10, sync_supported=False)
        d4 = LogcatDrain(adb4, use_sync_markers=False, popen_factory=lambda *a, **kw: c4, stop_grace_s=0.1)
        d4.start()
        c4.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "ok") + "\n")
        c4.write_stdout("--------- beginning of main\n" + _ts_line(2.0, "restarted") + "\n")
        self.assertTrue(_wait_until(lambda: d4.snapshot_section()["gap_detected"]))
        after4 = capture_fault_snapshot(adb4, logcat_drain=d4)
        self._assert_invalid_evidence_gap(diff_fault_snapshots(before, after4), "stream_restarted")

    def test_missing_sync_markers_clock_regression_inject_gap_and_not_quiesced(self):
        before = self._before_snap()

        # 1. Missing start sync marker -> start_marker_missing
        c1 = _PipeCollector()
        adb1 = _FakeDrainAdb(collector=c1, start_clock=0, end_clock=10, emit_start_marker=False)
        d1 = LogcatDrain(
            adb1,
            popen_factory=lambda *a, **kw: c1,
            start_timeout_s=0.06,
            flush_timeout_s=0.2,
            stop_grace_s=0.1,
        )
        d1.start()
        c1.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "ok") + "\n")
        self.assertTrue(_wait_until(lambda: d1.snapshot_section()["lines_scanned"] >= 1))
        after1 = capture_fault_snapshot(adb1, logcat_drain=d1)
        self._assert_invalid_evidence_gap(diff_fault_snapshots(before, after1), "start_marker_missing")

        # 2. Missing end/flush sync marker -> flush_marker_missing
        c2 = _PipeCollector()
        adb2 = _FakeDrainAdb(collector=c2, start_clock=0, end_clock=10, emit_end_marker=False)
        d2 = LogcatDrain(
            adb2,
            popen_factory=lambda *a, **kw: c2,
            start_timeout_s=0.5,
            flush_timeout_s=0.06,
            stop_grace_s=0.1,
        )
        d2.start()
        c2.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "ok") + "\n")
        self.assertTrue(_wait_until(lambda: d2.snapshot_section()["lines_scanned"] >= 1))
        after2 = capture_fault_snapshot(adb2, logcat_drain=d2)
        self._assert_invalid_evidence_gap(diff_fault_snapshots(before, after2), "flush_marker_missing")

        # 3. Clock regression -> clock_regression
        c3 = _PipeCollector()
        adb3 = _FakeDrainAdb(collector=c3, start_clock=50, end_clock=10, sync_supported=False)
        d3 = LogcatDrain(adb3, use_sync_markers=False, popen_factory=lambda *a, **kw: c3, stop_grace_s=0.1)
        d3.start()
        c3.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "ok") + "\n")
        self.assertTrue(_wait_until(lambda: d3.snapshot_section()["lines_scanned"] >= 1))
        after3 = capture_fault_snapshot(adb3, logcat_drain=d3)
        self._assert_invalid_evidence_gap(diff_fault_snapshots(before, after3), "clock_regression")

        # 4. Explicit inject_gap() -> custom gap_reason
        c4 = _PipeCollector()
        adb4 = _FakeDrainAdb(collector=c4, start_clock=0, end_clock=10, sync_supported=False)
        d4 = LogcatDrain(adb4, use_sync_markers=False, popen_factory=lambda *a, **kw: c4, stop_grace_s=0.1)
        d4.start()
        c4.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "ok") + "\n")
        self.assertTrue(_wait_until(lambda: d4.snapshot_section()["lines_scanned"] >= 1))
        d4.inject_gap("injected_gap_test")
        after4 = capture_fault_snapshot(adb4, logcat_drain=d4)
        self._assert_invalid_evidence_gap(diff_fault_snapshots(before, after4), "injected_gap_test")

        # 5. Not quiesced -> collector_not_quiesced
        c5 = _PipeCollector()
        adb5 = _FakeDrainAdb(collector=c5, start_clock=0, end_clock=10, sync_supported=False)
        d5 = LogcatDrain(adb5, use_sync_markers=False, popen_factory=lambda *a, **kw: c5, stop_grace_s=0.1)
        d5.start()
        c5.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "ok") + "\n" + _ts_line(5.0, "running") + "\n")
        self.assertTrue(_wait_until(lambda: d5.snapshot_section()["lines_scanned"] >= 2))
        # Snapshot section taken before stop() reports teardown_quiesced=False
        running_sec = d5.snapshot_section()
        d5.stop()
        after_nq = {**before, "logcat": running_sec}
        self._assert_invalid_evidence_gap(diff_fault_snapshots(before, after_nq), "collector_not_quiesced")

    def test_faults_with_concurrent_gap_preserves_device_fault_and_marks_invalid_evidence(self):
        before = self._before_snap()
        c = _PipeCollector()
        adb = _FakeDrainAdb(collector=c, start_clock=0, end_clock=10, sync_supported=False)
        d = LogcatDrain(adb, use_sync_markers=False, popen_factory=lambda *a, **kw: c, stop_grace_s=0.1)
        d.start()
        c.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "ok") + "\n")
        c.write_stdout(_ts_line(1.0, "FATAL EXCEPTION: main", tag="AndroidRuntime", level="E") + "\n")
        self.assertTrue(_wait_until(lambda: d.snapshot_section()["total_matches"] >= 1))
        d.inject_gap("post_fault_gap")
        after = capture_fault_snapshot(adb, logcat_drain=d)

        diff = diff_fault_snapshots(before, after)
        self.assertEqual(diff["status"], "FAULTS_DETECTED")
        self.assertFalse(diff["clean"])
        self.assertTrue(diff["gap_detected"])
        self.assertFalse(diff["evidence_valid"])
        self.assertTrue(diff["invalid_evidence"])
        self.assertEqual(diff["outcome_kind"], "device_fault")
        fo = diff["failure_outcome"]
        self.assertEqual(fo["failure_class"], FAILURE_SUSPECTED_DRIVER_FAULT)
        self.assertTrue(fo["driver_causation_allowed"])
        self.assertFalse(fo["details"]["evidence_valid"])
        self.assertIsNone(classify_fault_diff({"status": "CLEAN"}))

    def test_faults_wrap_wires_logcat_drain_when_logcat_lines_omitted(self):
        base = ["--------- beginning of main", _ts_line(-5.0, "ready")]
        collector = _PipeCollector()
        adb = _FakeDrainAdb(collector=collector, before_logcat="\n".join(base) + "\n", start_clock=0, end_clock=20)
        orig_shell = adb.shell

        def streaming_shell(*args: str, timeout: float = 15) -> str:
            if "run_ok" in " ".join(args):
                collector.write_stdout("\n".join(base) + "\n")
                collector.write_stdout(_ts_line(2.0, "workload ok") + "\n")
                return "ok\n"
            return orig_shell(*args, timeout=timeout)

        adb.shell = streaming_shell  # type: ignore[method-assign]
        out = io.StringIO()
        with (
            mock.patch("phonelab.__main__.Adb") as mock_adb_cls,
            mock.patch("phonelab.faults.subprocess.Popen", return_value=collector) as mock_popen,
            contextlib.redirect_stdout(out),
        ):
            mock_adb_cls.return_value.resolve.return_value = adb
            rc = cli_main(["faults", "wrap", "--json", "--", "run_ok"])

        self.assertEqual(rc, 0)
        mock_popen.assert_called_once()
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["diff"]["clean"])
        self.assertTrue(payload["diff"]["evidence_valid"])
        self.assertEqual(payload["diff"]["outcome_kind"], "clean")
        self.assertIsNone(payload["diff"]["failure_outcome"])

    def test_late_signature_on_truncated_drain_and_extra_snapshot_signatures(self):
        before = self._before_snap()
        c = _PipeCollector()
        adb = _FakeDrainAdb(collector=c, start_clock=0, end_clock=60, sync_supported=False)
        with mock.patch("phonelab.faults._MAX_LOGCAT_LINES", 10):
            d = LogcatDrain(
                adb,
                signatures=[SYNTH_DRAIN_SIG],
                use_sync_markers=False,
                popen_factory=lambda *a, **kw: c,
                stop_grace_s=0.1,
            )
            d.start()
            c.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "warmup") + "\n")
            c.write_stdout(_ts_line(1.0, "ring 1 wedged", tag="SynthCore") + "\n")
            for i in range(25):
                c.write_stdout(_ts_line(2.0 + i, f"pad {i}") + "\n")
            self.assertTrue(_wait_until(lambda: d.snapshot_section()["lines_scanned"] >= 27))
            # Pass BOTH the drain's table AND a dropbox table at snapshot time; logcat rule must not double-count.
            extra_db_sig = {
                "schema": "phonelab.fault-signatures.v1",
                "version": "1.0.0",
                "domain": "dbx",
                "signatures": [{"id": "dbx_hit", "source": "dropbox", "pattern": "never_hits"}],
            }
            after = capture_fault_snapshot(adb, logcat_drain=d, signatures=[SYNTH_DRAIN_SIG, extra_db_sig])

        # Known drain signature works even with dropped lines and is not double-counted
        diff_known = diff_fault_snapshots(before, after, signatures=[SYNTH_DRAIN_SIG, extra_db_sig])
        self.assertEqual(diff_known["status"], "FAULTS_DETECTED")
        self.assertEqual(diff_known["signature_matches"]["counts_by_id"], {"synth_drain_hang": 1})

        # Unregistered late logcat signature on truncated storage triggers stored_lines_truncated
        late_sig = {
            "schema": "phonelab.fault-signatures.v1",
            "version": "1.0.0",
            "domain": "late",
            "signatures": [{"id": "late_id", "source": "logcat", "pattern": "never_hits"}],
        }
        # Also test with a clean truncated drain (no prior fault) so status is GAP_DETECTED
        c_clean = _PipeCollector()
        adb_clean = _FakeDrainAdb(collector=c_clean, start_clock=0, end_clock=60, sync_supported=False)
        with mock.patch("phonelab.faults._MAX_LOGCAT_LINES", 10):
            d_clean = LogcatDrain(
                adb_clean,
                use_sync_markers=False,
                popen_factory=lambda *a, **kw: c_clean,
                stop_grace_s=0.1,
            )
            d_clean.start()
            c_clean.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "warmup") + "\n")
            for i in range(25):
                c_clean.write_stdout(_ts_line(2.0 + i, f"pad {i}") + "\n")
            self.assertTrue(_wait_until(lambda: d_clean.snapshot_section()["lines_scanned"] >= 26))
            after_clean = capture_fault_snapshot(adb_clean, logcat_drain=d_clean)
        self._assert_invalid_evidence_gap(
            diff_fault_snapshots(before, after_clean, signatures=[late_sig]),
            "stored_lines_truncated",
        )

    def test_end_marker_error_default_lock_dir_and_premature_stdout_eof(self):
        before = self._before_snap()

        # 1. START succeeds, END shell raises -> flush_marker_missing (never CLEAN)
        c_end = _PipeCollector()
        adb_end = _FakeDrainAdb(collector=c_end, start_clock=0, end_clock=10, sync_supported=True)
        orig_shell = adb_end.shell

        def _fail_end_shell(*args, **kwargs):
            if args[:3] == ("log", "-t", "phonelab.drain") and len(args) >= 4 and args[3].startswith("END:"):
                raise AdbError("adb transport error on END marker")
            return orig_shell(*args, **kwargs)

        adb_end.shell = _fail_end_shell
        d_end = LogcatDrain(adb_end, popen_factory=lambda *a, **kw: c_end, stop_grace_s=0.1, start_timeout_s=1.0)
        d_end.start()
        c_end.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "ok") + "\n")
        self.assertTrue(_wait_until(lambda: d_end.snapshot_section()["lines_scanned"] >= 1))
        after_end = capture_fault_snapshot(adb_end, logcat_drain=d_end)
        self._assert_invalid_evidence_gap(diff_fault_snapshots(before, after_end), "flush_marker_missing")

        # 2. Default lock dir resolves even when PHONELAB_LOCK_DIR is unset
        from phonelab.faults import _resolve_lease_binding

        env_clean = {k: v for k, v in os.environ.items() if k != "PHONELAB_LOCK_DIR"}
        with mock.patch.dict(os.environ, env_clean, clear=True):
            lock_dir_res, dev_res, gen_res, _owner_res = _resolve_lease_binding(
                {"device": "synth-phone", "generation": 2}, None, None, None, None
            )
        self.assertIsNotNone(lock_dir_res)
        self.assertEqual((dev_res, gen_res), ("synth-phone", 2))

        # 3. Premature stdout EOF without process exit -> stream_interrupted
        c_eof = _PipeCollector()
        adb_eof = _FakeDrainAdb(collector=c_eof, start_clock=0, end_clock=10, sync_supported=False)
        d_eof = LogcatDrain(adb_eof, use_sync_markers=False, popen_factory=lambda *a, **kw: c_eof, stop_grace_s=0.1)
        d_eof.start()
        c_eof.write_stdout("--------- beginning of main\n" + _ts_line(-5.0, "ok") + "\n")
        self.assertTrue(_wait_until(lambda: d_eof.snapshot_section()["lines_scanned"] >= 1))
        with c_eof._io_lock:
            c_eof._out_w.close()
        self.assertTrue(_wait_until(lambda: d_eof.snapshot_section()["gap_reason"] == "stream_interrupted"))
        after_eof = capture_fault_snapshot(adb_eof, logcat_drain=d_eof)
        self._assert_invalid_evidence_gap(diff_fault_snapshots(before, after_eof), "stream_interrupted")


if __name__ == "__main__":
    unittest.main()
