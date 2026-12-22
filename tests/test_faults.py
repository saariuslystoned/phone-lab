"""Unit tests for phonelab.faults crash, kernel cursor, PVR, GPU wedge, and faults CLI."""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from phonelab.__main__ import main as cli_main
from phonelab.adb import AdbError
from phonelab.faults import (
    FaultsError,
    VALID_VERDICTS,
    capture_fault_snapshot,
    check_stuck_gpu,
    diff_fault_snapshots,
    is_env_dump_line,
    load_signature_table,
    parse_dmesg,
    parse_dropbox,
    parse_kmsg,
    parse_logcat_faults,
    parse_pvr_debug_dump,
    register_faults_cli,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
EDGETPU_SIG_FIXTURE = FIXTURES_DIR / "fault_signatures_edgetpu.json"
WINDOW_CASES_FIXTURE = FIXTURES_DIR / "fault_window_cases.json"

FAKE_SERIAL = "9Z8Y7X6W5V4U"
FAKE_LAN = "198.51.100.77:5555"

LOGCAT_FAULTY = f"""2026-12-13 12:00:01.100 +0000  1000  1001 E AndroidRuntime: FATAL EXCEPTION: main on {FAKE_SERIAL}
2026-12-13 12:00:02.200 +0000  1000  1001 F libc    : Fatal signal 11 (SIGSEGV) from {FAKE_LAN}
2026-12-13 12:00:03.300 +0000  1000  1001 E ActivityManager: ANR in com.example.demo
2026-12-13 12:00:04.400 +0000  1000  1001 E Vulkan  : VK_ERROR_DEVICE_LOST
2026-12-13 12:00:05.500 +0000  1000  1001 E PVR     : GPU fault HWR Fence timeout
"""

DROPBOX_SAMPLE = """Drop box contents: 4 entries
2026-12-13 12:00:01 system_app_anr (text, 1200 bytes)
2026-12-13 12:00:02 data_app_native_crash (text, 2400 bytes)
2026-12-13 12:00:03 SYSTEM_TOMBSTONE (compressed text, 4096 bytes)
2026-12-13 12:00:04 data_app_crash (text, 900 bytes)
"""

KMSG_BEFORE = """6,100,1000000,-;thermal: initialized
6,101,1005000,-;display: vsync enabled
"""

KMSG_AFTER_FAULT = """6,100,1000000,-;thermal: initialized
6,101,1005000,-;display: vsync enabled
3,102,2000000,-;PVR_K:(Error): RGXFW HWR triggered on GPU
3,103,2005000,-;iommu: MMU page fault at 0xdeadbeef
4,104,2010000,-;watchdog: CPU0 soft lockup detected
"""

PVR_BEFORE = """--- PVR Debug Dump ---
HWR Count: 0
Recovery Count: 0
"""

PVR_AFTER = """--- PVR Debug Dump ---
HWR Count: 2
Recovery Count: 2
"""


class FakeFaultsAdb:
    def __init__(
        self,
        *,
        logcat: str = "2026-12-13 12:00:00.000 +0000 100 100 I Tag: ok\n",
        dropbox: str = "Drop box contents: 0 entries\n",
        boot_id: str = "boot-uuid-1",
        kmsg: str = KMSG_BEFORE,
        dmesg: str = "",
        pvr: str = PVR_BEFORE,
        gpu_cur: str = "400000000",
        gpu_max: str = "850000000",
        gpu_min: str = "150000000",
        unrooted_deny: bool = False,
        device_clock: str = "",
    ):
        self.serial = FAKE_SERIAL
        self.model = "Test Phone"
        self.tag = "test-phone"
        self.logcat = logcat
        self.dropbox = dropbox
        self.boot_id = boot_id
        self.kmsg = kmsg
        self.dmesg = dmesg
        self.pvr = pvr
        self.gpu_cur = gpu_cur
        self.gpu_max = gpu_max
        self.gpu_min = gpu_min
        self.unrooted_deny = unrooted_deny
        self.device_clock = device_clock

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>") if self.serial else text

    def shell(self, *args: str, timeout: float = 15) -> str:
        cmd = " ".join(args)
        if args[:2] == ("logcat", "-d"):
            self.logcat_args = args
            if "-t" not in args:
                return self.logcat
            rows = [ln for ln in self.logcat.splitlines() if not ln.startswith("-----")]
            return "--------- beginning of main\n" + "\n".join(rows[-int(args[args.index("-t") + 1]):]) + "\n"
        if args == ("date", "+%s"):
            return self.device_clock + "\n"
        if args[:2] == ("dumpsys", "dropbox"):
            return self.dropbox
        if args[:2] == ("cat", "/proc/sys/kernel/random/boot_id"):
            return self.boot_id + "\n"
        if len(args) == 1 and "/dev/kmsg" in cmd and cmd.endswith("; true"):
            if self.unrooted_deny:
                raise AdbError("Permission denied")
            return self.kmsg
        if args == ("dmesg",):
            if self.unrooted_deny:
                return "dmesg: klogctl: Operation not permitted\n"
            return self.dmesg
        if args[:2] == ("cat", "/proc/pvr/gpu00/debug_dump"):
            if self.unrooted_deny:
                raise AdbError("Permission denied")
            return self.pvr
        if len(args) == 1 and "devfreq" in cmd and cmd.endswith("; true"):
            if self.unrooted_deny:
                return ""
            return (
                f"FILE:/sys/class/devfreq/1c000000.gpu/cur_freq={self.gpu_cur}\n"
                f"FILE:/sys/class/devfreq/1c000000.gpu/max_freq={self.gpu_max}\n"
                f"FILE:/sys/class/devfreq/1c000000.gpu/min_freq={self.gpu_min}\n"
            )
        if "run_ok" in cmd:
            return "run ok\n"
        return ""


class FaultParserTests(unittest.TestCase):
    def test_parse_logcat_faults_and_redaction(self):
        res = parse_logcat_faults(LOGCAT_FAULTY, adb=FakeFaultsAdb())
        self.assertEqual(res["counts"]["fatal_exception"], 1)
        self.assertEqual(res["counts"]["native_signal"], 1)
        self.assertEqual(res["counts"]["anr"], 1)
        self.assertEqual(res["counts"]["vulkan_device_lost"], 1)
        self.assertEqual(res["counts"]["gpu_fault"], 1)
        joined = json.dumps(res)
        self.assertNotIn(FAKE_SERIAL, joined)
        self.assertNotIn(FAKE_LAN, joined)

    def test_parse_dropbox(self):
        res = parse_dropbox(DROPBOX_SAMPLE)
        self.assertEqual(res["counts"]["anr"], 1)
        self.assertEqual(res["counts"]["native_crash"], 1)
        self.assertEqual(res["counts"]["tombstone"], 1)
        self.assertEqual(res["counts"]["crash"], 1)

    def test_parse_kmsg_dmesg_and_pvr(self):
        km = parse_kmsg(KMSG_AFTER_FAULT)
        self.assertTrue(km["readable"])
        self.assertEqual((km["min_seq"], km["max_seq"]), (100, 104))
        self.assertEqual(km["counts"]["hwr"], 1)
        self.assertEqual(km["counts"]["mmu_fault"], 1)
        self.assertEqual(km["counts"]["watchdog"], 1)

        dm = parse_dmesg("[  12.345678] GPU fault detected\n[  12.400000] watchdog: lockup\n")
        self.assertTrue(dm["readable"])
        self.assertEqual(dm["counts"]["mmu_fault"], 1)
        self.assertEqual(dm["counts"]["watchdog"], 1)

        dm_denied = parse_dmesg("dmesg: klogctl: Operation not permitted\n")
        self.assertFalse(dm_denied["readable"])

        pvr = parse_pvr_debug_dump(PVR_AFTER)
        self.assertTrue(pvr["readable"])
        self.assertEqual(pvr["hwr_count"], 2)
        self.assertEqual(pvr["recovery_count"], 2)

        pvr_absent = parse_pvr_debug_dump("")
        self.assertFalse(pvr_absent["readable"])


class SnapshotDiffAndCursorTests(unittest.TestCase):
    def test_unrooted_degradation_and_clean_diff(self):
        adb = FakeFaultsAdb(unrooted_deny=True)
        before = capture_fault_snapshot(adb)
        after = capture_fault_snapshot(adb)
        self.assertFalse(before["kernel"]["readable"])
        self.assertFalse(before["pvr"]["readable"])
        diff = diff_fault_snapshots(before, after)
        self.assertEqual(diff["status"], "CLEAN")
        self.assertTrue(diff["clean"])

    def test_faults_detected_across_all_sources(self):
        adb_before = FakeFaultsAdb()
        before = capture_fault_snapshot(adb_before)

        adb_after = FakeFaultsAdb(
            logcat=LOGCAT_FAULTY,
            dropbox=DROPBOX_SAMPLE,
            kmsg=KMSG_AFTER_FAULT,
            pvr=PVR_AFTER,
        )
        after = capture_fault_snapshot(adb_after)
        diff = diff_fault_snapshots(before, after)
        self.assertEqual(diff["status"], "FAULTS_DETECTED")
        self.assertFalse(diff["clean"])
        self.assertGreaterEqual(diff["logcat"]["new_count"], 5)
        self.assertEqual(diff["dropbox"]["anr_delta"], 1)
        self.assertEqual(diff["dropbox"]["native_crash_delta"], 1)
        self.assertEqual(diff["dropbox"]["tombstone_delta"], 1)
        self.assertEqual(diff["kernel"]["new_count"], 3)
        self.assertEqual(diff["pvr"]["hwr_delta"], 2)
        self.assertEqual(diff["pvr"]["recovery_delta"], 2)

    def test_gap_and_boot_reset_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            cursor = Path(tmp) / "kmsg_cursor.json"
            adb1 = FakeFaultsAdb(boot_id="boot-1", kmsg=KMSG_BEFORE)
            s1 = capture_fault_snapshot(adb1, cursor_path=cursor)
            self.assertFalse(s1["kernel"]["gap_detected"])

            # Ring buffer wrapped past seq 101 -> min_seq=150
            adb_gap = FakeFaultsAdb(boot_id="boot-1", kmsg="6,150,2000000,-;ok\n6,151,2001000,-;ok2\n")
            s_gap = capture_fault_snapshot(adb_gap, cursor_path=cursor)
            self.assertTrue(s_gap["kernel"]["gap_detected"])
            diff_gap = diff_fault_snapshots(s1, s_gap)
            self.assertEqual(diff_gap["status"], "GAP_DETECTED")
            self.assertFalse(diff_gap["clean"])

            # Boot reset
            adb_reboot = FakeFaultsAdb(boot_id="boot-2", kmsg="6,1,100,-;cold boot\n")
            s_reboot = capture_fault_snapshot(adb_reboot, cursor_path=cursor)
            self.assertTrue(s_reboot["kernel"]["boot_reset"])
            diff_reboot = diff_fault_snapshots(s1, s_reboot)
            self.assertEqual(diff_reboot["status"], "GAP_DETECTED")
            self.assertTrue(diff_reboot["boot_reset"])


def _log_line(offset_s: float, msg: str, *, tag: str = "SynthApp") -> str:
    """One `threadtime,year,zone` line `offset_s` after 2026-12-13 12:00:00 UTC."""
    at = dt.datetime(2026, 12, 13, 12, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=offset_s)
    return f"{at:%Y-%m-%d %H:%M:%S}.{at.microsecond // 1000:03d} +0000  1000  1001 I {tag}: {msg}"


def _device_clock(offset_s: int) -> str:
    return str(int(dt.datetime(2026, 12, 13, 12, tzinfo=dt.timezone.utc).timestamp()) + offset_s)


SYNTH_HANG_MSG = "ring 3 stopped responding"
SYNTH_HANG_SIGS = {
    "schema": "phonelab.fault-signatures.v1",
    "version": "0.1.0",
    "domain": "synthcore",
    "signatures": [{"id": "synth_ring_hang", "source": "logcat", "pattern": "SynthCore: ring \\d+ stopped responding"}],
}


class LogcatWindowTests(unittest.TestCase):
    """`faults diff` must cover the whole before->after window or say that it could not."""

    BASE = ["--------- beginning of main", _log_line(-60, "warmup"), _log_line(-1, "ready")]

    def _snap(self, lines: list[str], clock: int, **kw) -> dict:
        adb = FakeFaultsAdb(logcat="\n".join(lines) + "\n", device_clock=_device_clock(clock), unrooted_deny=True)
        return capture_fault_snapshot(adb, **{"logcat_lines": None, **kw})

    def _long_run(self) -> list[str]:
        """A hang 1 s into the run followed by 3000 ordinary lines."""
        return [
            *self.BASE,
            _log_line(1, SYNTH_HANG_MSG, tag="SynthCore"),
            *(_log_line(2 + i * 0.1, f"frame {i}") for i in range(3000)),
        ]

    def test_signature_table_flips_clean_to_fault_for_hang_outside_last_400_lines(self):
        before = self._snap(self.BASE, 0)
        after = self._snap(self._long_run(), 400)
        without = diff_fault_snapshots(before, after)
        self.assertEqual((without["status"], without["logcat"]["gap_reason"]), ("CLEAN", None))

        at_diff = diff_fault_snapshots(before, after, signatures=[SYNTH_HANG_SIGS])
        self.assertEqual(at_diff["status"], "FAULTS_DETECTED")
        self.assertEqual(at_diff["signature_matches"]["counts_by_id"], {"synth_ring_hang": 1})
        self.assertEqual(at_diff["domain_verdicts"]["synthcore"], "fault")

        at_capture = diff_fault_snapshots(before, self._snap(self._long_run(), 400, signatures=[SYNTH_HANG_SIGS]))
        self.assertEqual(at_capture["status"], "FAULTS_DETECTED")

    def test_explicit_short_tail_is_a_gap_never_clean(self):
        before = self._snap(self.BASE, 0)
        diff = diff_fault_snapshots(before, self._snap(self._long_run(), 400, logcat_lines=400))
        self.assertEqual((diff["status"], diff["clean"]), ("GAP_DETECTED", False))
        self.assertEqual(diff["logcat"]["gap_reason"], "rolled_over")
        self.assertEqual(diff["source_verdicts"]["logcat"], "unavailable")

    def test_rollover_is_judged_per_buffer(self):
        old_crash = ["--------- beginning of crash", _log_line(-90_000, "old entry")]
        before = self._snap([*old_crash, *self.BASE], 0)
        # `main` was evicted past "before"; the ancient `crash` line must not hide that.
        rolled = self._snap([*old_crash, "--------- beginning of main", _log_line(30, "later")], 60)
        self.assertEqual(diff_fault_snapshots(before, rolled)["status"], "GAP_DETECTED")
        # A buffer that was present before and is now empty was cleared.
        cleared = self._snap(self.BASE, 60)
        self.assertEqual(diff_fault_snapshots(before, cleared)["logcat"]["gap_reason"], "rolled_over")
        # Same oldest line on both sides: nothing was evicted, even just after a `logcat -c`.
        fresh = ["--------- beginning of main", _log_line(0.4, "first line after clear")]
        kept = diff_fault_snapshots(self._snap(fresh, 0), self._snap([*fresh, _log_line(30, "later")], 60))
        self.assertEqual(kept["status"], "CLEAN")

    def test_kernel_log_buffer_is_read_and_its_first_entry_is_not_a_rollover(self):
        adb = FakeFaultsAdb()
        capture_fault_snapshot(adb)
        self.assertIn("kernel", adb.logcat_args[adb.logcat_args.index("-b") + 1].split(","))

        before = self._snap(self.BASE, 0)
        hang = ["--------- beginning of kernel", _log_line(5, SYNTH_HANG_MSG, tag="SynthCore")]
        after = self._snap([*self.BASE, *hang, _log_line(6, "ok")], 10)
        self.assertEqual(diff_fault_snapshots(before, after)["logcat"]["gap_reason"], None)
        self.assertEqual(diff_fault_snapshots(before, after, signatures=[SYNTH_HANG_SIGS])["status"], "FAULTS_DETECTED")

    def test_faults_before_the_window_are_not_new(self):
        old_fault = [self.BASE[0], _log_line(-50, "FATAL EXCEPTION: main"), _log_line(-49, SYNTH_HANG_MSG, tag="SynthCore")]
        # A short "before" tail never saw the old lines; the full "after" read does.
        before = self._snap([*old_fault, _log_line(-1, "ready")], 0, logcat_lines=1)
        after = self._snap([*old_fault, _log_line(-1, "ready"), _log_line(5, "ok")], 10)
        self.assertEqual(diff_fault_snapshots(before, after, signatures=[SYNTH_HANG_SIGS])["status"], "CLEAN")

    def test_old_matches_never_crowd_out_a_new_one(self):
        noisy = [self.BASE[0], *(_log_line(-300 + i * 0.5, "SIGABRT") for i in range(500))]
        diff = diff_fault_snapshots(
            self._snap(noisy, 0), self._snap([*noisy, _log_line(5, "SIGSEGV")], 10)
        )
        self.assertEqual((diff["status"], diff["logcat"]["new_count"]), ("FAULTS_DETECTED", 1))

    def test_unprovable_windows_are_gaps(self):
        before = self._snap(self.BASE, 0)
        ok = self._snap([*self.BASE, _log_line(5, "ok")], 10)
        backwards = self._snap(self.BASE, -30)
        self.assertEqual(diff_fault_snapshots(before, backwards)["logcat"]["gap_reason"], "clock_regression")

        lost = {**ok, "logcat": {**ok["logcat"], "readable": False}}
        self.assertEqual(diff_fault_snapshots(before, lost)["logcat"]["gap_reason"], "unavailable")

        legacy = {**ok, "logcat": {k: v for k, v in ok["logcat"].items() if k not in ("buffers", "device_time_s")}}
        self.assertEqual(diff_fault_snapshots(before, legacy)["logcat"]["gap_reason"], "no_coverage_record")

    def test_late_signature_table_on_truncated_storage_is_a_gap(self):
        before = self._snap(self.BASE, 0)
        with mock.patch("phonelab.faults._MAX_LOGCAT_LINES", 1000):
            late = self._snap(self._long_run(), 400)
            recorded = self._snap(self._long_run(), 400, signatures=[SYNTH_HANG_SIGS])
        self.assertEqual(len(late["logcat"]["lines"]), 1000)
        diff = diff_fault_snapshots(before, late, signatures=[SYNTH_HANG_SIGS])
        self.assertEqual((diff["status"], diff["logcat"]["gap_reason"]), ("GAP_DETECTED", "stored_lines_truncated"))
        self.assertEqual(diff_fault_snapshots(before, recorded, signatures=[SYNTH_HANG_SIGS])["status"], "FAULTS_DETECTED")

    def test_environment_dumps_are_neither_scanned_nor_stored(self):
        dumps = [
            "env: SYNTH_GPU_DEBUG=error PATH=/system/bin SYNTH_MODE=fast LANG=en",
            "SYNTH_GPU_ON_ERROR=reset",
            "starting with SYNTH_API_TOKEN=synthetic-value gpu error=0",
        ]
        before = self._snap(self.BASE, 0)
        after = self._snap([*self.BASE, *(_log_line(5 + i, msg) for i, msg in enumerate(dumps))], 10)
        self.assertNotIn("SYNTH_", json.dumps(after))
        diff = diff_fault_snapshots(before, after)
        self.assertEqual((diff["status"], diff["logcat"]["env_lines_excluded"]), ("CLEAN", 3))

        # Register dumps and `key=value` fault lines look similar but must still be scanned.
        for msg in ("gpu fault STATUS=0x1 ADDR=0x2 CTX=3 TTBR=0xff", "gpu error: FAULT_TYPE=translation"):
            self.assertFalse(is_env_dump_line(_log_line(5, msg)), msg)
            faulted = self._snap([*self.BASE, _log_line(5, msg)], 10)
            self.assertEqual(diff_fault_snapshots(before, faulted)["status"], "FAULTS_DETECTED", msg)

    def test_unclassified_dropbox_tags_warn_and_signatures_promote_them(self):
        lines = [*self.BASE, _log_line(5, "ok")]
        before = self._snap(self.BASE, 0)
        after = self._snap(lines, 10)
        after["dropbox"] = parse_dropbox(
            "2026-12-13 12:00:05 SubsystemRestart (text, 10 bytes)\n2026-12-13 12:00:06 SubsystemRestart (text, 10 bytes)\n"
        )
        diff = diff_fault_snapshots(before, after)
        self.assertEqual((diff["status"], diff["total_new_faults"]), ("CLEAN", 0))
        self.assertEqual(diff["warnings"], [{"source": "dropbox", "tag": "SubsystemRestart", "count": 2}])

        table = {"version": "1", "signatures": [{"id": "restart", "source": "dropbox", "pattern": "12:00:05 SubsystemRestart"}]}
        promoted = diff_fault_snapshots(before, after, signatures=[table])
        self.assertEqual(promoted["status"], "FAULTS_DETECTED")
        self.assertEqual(promoted["warnings"][0]["count"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / "b.json", Path(tmp) / "a.json"]
            for path, snap in zip(paths, (before, after)):
                path.write_text(json.dumps(snap), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli_main(["faults", "diff", *map(str, paths)])
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().strip(), "status=CLEAN new_faults=0 gap=False warnings=SubsystemRestart:2")

    def test_cli_out_file_keeps_full_window_and_stdout_stays_short(self):
        adb = FakeFaultsAdb(logcat="\n".join(self._long_run()) + "\n", device_clock=_device_clock(400))
        with tempfile.TemporaryDirectory() as tmp, mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
            mock_adb_cls.return_value.resolve.return_value = adb
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli_main(["faults", "snapshot", "--out", f"{tmp}/a.json", "--json"]), 0)
            saved = json.loads(Path(tmp, "a.json").read_text(encoding="utf-8"))
        shown = json.loads(out.getvalue())
        self.assertEqual((len(saved["logcat"]["lines"]), saved["logcat"]["lines_dropped"]), (3003, 0))
        self.assertEqual((len(shown["logcat"]["lines"]), shown["logcat"]["lines_dropped"]), (1000, 2003))

    def test_check_gpu_text_prints_degraded(self):
        for deny, expected in ((True, "degraded=True"), (False, "degraded=False")):
            out = io.StringIO()
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls, contextlib.redirect_stdout(out):
                mock_adb_cls.return_value.resolve.return_value = FakeFaultsAdb(unrooted_deny=deny)
                self.assertEqual(cli_main(["faults", "check-gpu", "--samples", "1"]), 0)
            self.assertIn(expected, out.getvalue())
            self.assertEqual("health not verified" in out.getvalue(), deny)


class StuckGpuAndCliTests(unittest.TestCase):
    def test_check_stuck_gpu_variants(self):
        healthy = check_stuck_gpu(FakeFaultsAdb(), samples=3, interval_s=0.0, sleep_fn=lambda _s: None)
        self.assertTrue(healthy["ok"])
        self.assertFalse(healthy["wedged"])

        pinned = check_stuck_gpu(
            FakeFaultsAdb(gpu_cur="850000000", gpu_max="850000000", gpu_min="150000000"),
            samples=3,
            interval_s=0.0,
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(pinned["wedged"])
        self.assertFalse(pinned["ok"])

        probe_fail = check_stuck_gpu(
            FakeFaultsAdb(unrooted_deny=True),
            samples=2,
            interval_s=0.0,
            vulkan_probe=lambda _a: {"ok": False},
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(probe_fail["wedged"])
        self.assertFalse(probe_fail["vulkan_probe_ok"])

        unrooted_ok = check_stuck_gpu(
            FakeFaultsAdb(unrooted_deny=True), samples=2, interval_s=0.0, sleep_fn=lambda _s: None
        )
        self.assertTrue(unrooted_ok["ok"])
        self.assertTrue(unrooted_ok["degraded"])

    def test_faults_cli_snapshot_diff_check_gpu_and_wrap(self):
        adb = FakeFaultsAdb()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            before_p = tmp_path / "before.json"
            after_p = tmp_path / "after.json"

            buf = io.StringIO()
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
                mock_adb_cls.return_value.resolve.return_value = adb
                with contextlib.redirect_stdout(buf):
                    rc = cli_main(["faults", "snapshot", "--out", str(before_p), "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(before_p.is_file())

            # Mutate adb to simulate fault and write after.json
            adb.logcat = LOGCAT_FAULTY
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
                mock_adb_cls.return_value.resolve.return_value = adb
                with contextlib.redirect_stdout(io.StringIO()):
                    rc2 = cli_main(["faults", "snapshot", "--out", str(after_p), "--json"])
            self.assertEqual(rc2, 0)

            # `faults diff` runs without touching Adb()
            diff_buf = io.StringIO()
            with mock.patch("phonelab.__main__.Adb", side_effect=AssertionError("should not resolve Adb for diff")):
                with contextlib.redirect_stdout(diff_buf):
                    rc_diff = cli_main(["faults", "diff", str(before_p), str(after_p), "--json"])
            self.assertEqual(rc_diff, 3)
            self.assertEqual(json.loads(diff_buf.getvalue())["status"], "FAULTS_DETECTED")

            # `faults check-gpu` wedged -> exit 3
            wedged_adb = FakeFaultsAdb(gpu_cur="850000000", gpu_max="850000000")
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
                mock_adb_cls.return_value.resolve.return_value = wedged_adb
                with contextlib.redirect_stdout(io.StringIO()):
                    rc_gpu = cli_main(["faults", "check-gpu", "--samples", "2", "--interval", "0", "--json"])
            self.assertEqual(rc_gpu, 3)

            # `faults wrap` clean -> exit 0
            clean_adb = FakeFaultsAdb()
            wrap_buf = io.StringIO()
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
                mock_adb_cls.return_value.resolve.return_value = clean_adb
                with contextlib.redirect_stdout(wrap_buf):
                    rc_wrap = cli_main(["faults", "wrap", "--check-gpu", "--json", "--", "run_ok"])
            self.assertEqual(rc_wrap, 0)
            self.assertTrue(json.loads(wrap_buf.getvalue())["ok"])

    def test_cli_registration_handles_parent_with_json_flag(self):
        import argparse

        parser = argparse.ArgumentParser(prog="phonelab")
        sub = parser.add_subparsers(dest="command", required=True)
        parent = argparse.ArgumentParser(add_help=False)
        parent.add_argument("--json", action="store_true")
        register_faults_cli(sub, parent)
        ns = parser.parse_args(["faults", "snapshot", "--json"])
        self.assertTrue(ns.json)


class ThreeStateVerdictsContinuityAndSignaturesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cases = json.loads(WINDOW_CASES_FIXTURE.read_text(encoding="utf-8"))
        self.sig_sha256 = hashlib.sha256(EDGETPU_SIG_FIXTURE.read_bytes()).hexdigest()

    def _assert_valid_3state(self, verdicts: dict[str, str]) -> None:
        for src, v in verdicts.items():
            self.assertIn(v, VALID_VERDICTS, f"source {src!r} has non-3-state verdict {v!r}")

    def test_case_1_ring_buffer_wrap_kmsg_and_dmesg(self):
        c = self.cases["ring_buffer_wrap"]
        # kmsg wrap
        b_km = capture_fault_snapshot(FakeFaultsAdb(boot_id=c["boot_id"], kmsg=c["before_kmsg"]))
        a_km = capture_fault_snapshot(FakeFaultsAdb(boot_id=c["boot_id"], kmsg=c["after_kmsg"]))
        diff_km = diff_fault_snapshots(b_km, a_km)
        self._assert_valid_3state(diff_km["source_verdicts"])
        self.assertFalse(diff_km["continuity"]["continuity_ok"])
        self.assertEqual(diff_km["continuity"]["discontinuity_reason"], "wrap")
        self.assertTrue(diff_km["continuity"]["wrap_detected"])
        self.assertEqual(diff_km["source_verdicts"]["kernel"], "unavailable")
        self.assertEqual(diff_km["status"], "GAP_DETECTED")
        self.assertFalse(diff_km["clean"])

        # dmesg wrap
        b_dm = capture_fault_snapshot(FakeFaultsAdb(boot_id=c["boot_id"], kmsg="", dmesg=c["before_dmesg"]))
        a_dm = capture_fault_snapshot(FakeFaultsAdb(boot_id=c["boot_id"], kmsg="", dmesg=c["after_dmesg"]))
        diff_dm = diff_fault_snapshots(b_dm, a_dm)
        self._assert_valid_3state(diff_dm["source_verdicts"])
        self.assertFalse(diff_dm["continuity"]["continuity_ok"])
        self.assertEqual(diff_dm["continuity"]["discontinuity_reason"], "wrap")
        self.assertTrue(diff_dm["continuity"]["wrap_detected"])
        self.assertEqual(diff_dm["source_verdicts"]["kernel"], "unavailable")
        self.assertFalse(diff_dm["clean"])

    def test_case_2_sequence_and_timestamp_gap_kmsg_and_dmesg(self):
        c = self.cases["sequence_or_timestamp_gap"]
        # kmsg sequence gap (min_seq unchanged, internal sequence jump 201 -> 240)
        b_km = capture_fault_snapshot(FakeFaultsAdb(boot_id=c["boot_id"], kmsg=c["before_kmsg"]))
        a_km = capture_fault_snapshot(FakeFaultsAdb(boot_id=c["boot_id"], kmsg=c["after_kmsg"]))
        diff_km = diff_fault_snapshots(b_km, a_km)
        self._assert_valid_3state(diff_km["source_verdicts"])
        self.assertFalse(diff_km["continuity"]["continuity_ok"])
        self.assertEqual(diff_km["continuity"]["discontinuity_reason"], "gap")
        self.assertFalse(diff_km["continuity"]["wrap_detected"])
        self.assertTrue(diff_km["continuity"]["gap_detected"])
        self.assertEqual(diff_km["source_verdicts"]["kernel"], "unavailable")
        self.assertFalse(diff_km["clean"])

        # dmesg dropped-messages gap
        b_dm = capture_fault_snapshot(FakeFaultsAdb(boot_id=c["boot_id"], kmsg="", dmesg=c["before_dmesg"]))
        a_dm = capture_fault_snapshot(FakeFaultsAdb(boot_id=c["boot_id"], kmsg="", dmesg=c["after_dmesg"]))
        diff_dm = diff_fault_snapshots(b_dm, a_dm)
        self._assert_valid_3state(diff_dm["source_verdicts"])
        self.assertFalse(diff_dm["continuity"]["continuity_ok"])
        self.assertEqual(diff_dm["continuity"]["discontinuity_reason"], "gap")
        self.assertEqual(diff_dm["source_verdicts"]["kernel"], "unavailable")
        self.assertFalse(diff_dm["clean"])

    def test_case_3_device_reboot_via_boot_id_and_monotonic_clock_regression(self):
        c = self.cases["device_reboot"]
        # Reboot detected via boot_id change
        b1 = capture_fault_snapshot(FakeFaultsAdb(boot_id=c["before_boot_id"], kmsg=c["before_kmsg"]))
        a1 = capture_fault_snapshot(FakeFaultsAdb(boot_id=c["after_boot_id"], kmsg=c["after_kmsg"]))
        diff1 = diff_fault_snapshots(b1, a1)
        self._assert_valid_3state(diff1["source_verdicts"])
        self.assertFalse(diff1["continuity"]["continuity_ok"])
        self.assertEqual(diff1["continuity"]["discontinuity_reason"], "reboot")
        self.assertTrue(diff1["continuity"]["reboot_detected"])
        self.assertEqual(diff1["source_verdicts"]["kernel"], "unavailable")
        self.assertFalse(diff1["clean"])

        # Reboot detected via monotonic dmesg clock regression even when boot_id is unreadable ("")
        b2 = capture_fault_snapshot(FakeFaultsAdb(boot_id="", kmsg="", dmesg=c["before_dmesg"]))
        a2 = capture_fault_snapshot(FakeFaultsAdb(boot_id="", kmsg="", dmesg=c["after_dmesg"]))
        diff2 = diff_fault_snapshots(b2, a2)
        self._assert_valid_3state(diff2["source_verdicts"])
        self.assertFalse(diff2["continuity"]["continuity_ok"])
        self.assertEqual(diff2["continuity"]["discontinuity_reason"], "reboot")
        self.assertTrue(diff2["continuity"]["reboot_detected"])
        self.assertEqual(diff2["source_verdicts"]["kernel"], "unavailable")
        self.assertFalse(diff2["clean"])

    def test_case_4_clean_uninterrupted_window(self):
        c = self.cases["clean_window"]
        b = capture_fault_snapshot(FakeFaultsAdb(boot_id=c["boot_id"], kmsg=c["before_kmsg"]))
        a = capture_fault_snapshot(FakeFaultsAdb(boot_id=c["boot_id"], kmsg=c["after_kmsg"]))
        diff = diff_fault_snapshots(b, a, signatures=[EDGETPU_SIG_FIXTURE])
        self._assert_valid_3state(diff["source_verdicts"])
        self.assertTrue(diff["clean"])
        self.assertEqual(diff["status"], "CLEAN")
        self.assertTrue(diff["continuity"]["continuity_ok"])
        self.assertIsNone(diff["continuity"]["discontinuity_reason"])
        self.assertEqual(
            diff["source_verdicts"],
            {"kernel": "clean", "logcat": "clean", "dropbox": "clean", "pvr": "clean", "edgetpu": "clean"},
        )

    def test_case_5_unavailable_unrooted_kernel_source_never_reports_clean(self):
        adb = FakeFaultsAdb(unrooted_deny=True)
        b = capture_fault_snapshot(adb, signatures=[EDGETPU_SIG_FIXTURE])
        a = capture_fault_snapshot(adb, signatures=[EDGETPU_SIG_FIXTURE])
        self._assert_valid_3state(b["source_verdicts"])
        self.assertEqual(b["source_verdicts"]["kernel"], "unavailable")
        self.assertEqual(b["source_verdicts"]["pvr"], "unavailable")
        self.assertEqual(b["source_verdicts"]["edgetpu"], "unavailable")
        self.assertEqual(b["source_verdicts"]["logcat"], "clean")
        self.assertEqual(b["source_verdicts"]["dropbox"], "clean")

        diff = diff_fault_snapshots(b, a)
        self._assert_valid_3state(diff["source_verdicts"])
        self.assertEqual(diff["source_verdicts"]["kernel"], "unavailable")
        self.assertEqual(diff["source_verdicts"]["pvr"], "unavailable")
        self.assertEqual(diff["source_verdicts"]["edgetpu"], "unavailable")
        self.assertFalse(diff["continuity"]["continuity_ok"])
        self.assertEqual(diff["continuity"]["discontinuity_reason"], "unavailable")

    def test_case_6_external_json_signature_matched_domain_fault_and_cli_flags(self):
        c = self.cases["domain_signature_fault"]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            extra_sig = tmp_p / "freesched_sigs.json"
            extra_sig.write_text(
                json.dumps(
                    {
                        "schema": "phonelab.fault-signatures.v1",
                        "version": "0.3.0",
                        "domain": "freesched",
                        "signatures": [
                            {
                                "id": "freesched_deadline_miss",
                                "source": "logcat",
                                "pattern": "FreeSched:\\s+hard\\s+deadline\\s+violation",
                                "severity": "error",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            extra_sha = hashlib.sha256(extra_sig.read_bytes()).hexdigest()

            before_p = tmp_p / "before.json"
            after_p = tmp_p / "after.json"

            adb_before = FakeFaultsAdb(boot_id=c["boot_id"], kmsg=c["before_kmsg"])
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
                mock_adb_cls.return_value.resolve.return_value = adb_before
                with contextlib.redirect_stdout(io.StringIO()):
                    rc1 = cli_main(
                        [
                            "faults",
                            "snapshot",
                            "--signatures",
                            str(EDGETPU_SIG_FIXTURE),
                            "--signatures",
                            str(extra_sig),
                            "--out",
                            str(before_p),
                            "--json",
                        ]
                    )
            self.assertEqual(rc1, 0)

            adb_after = FakeFaultsAdb(boot_id=c["boot_id"], kmsg=c["after_kmsg"])
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
                mock_adb_cls.return_value.resolve.return_value = adb_after
                with contextlib.redirect_stdout(io.StringIO()):
                    rc2 = cli_main(["faults", "snapshot", "--out", str(after_p), "--json"])
            self.assertEqual(rc2, 0)

            # Evaluate repeatable --signatures on `faults diff`
            diff_out = io.StringIO()
            with contextlib.redirect_stdout(diff_out):
                rc_diff = cli_main(
                    [
                        "faults",
                        "diff",
                        str(before_p),
                        str(after_p),
                        "--signatures",
                        str(EDGETPU_SIG_FIXTURE),
                        "--signatures",
                        str(extra_sig),
                        "--json",
                    ]
                )
            self.assertEqual(rc_diff, 3)
            payload = json.loads(diff_out.getvalue())
            self.assertEqual(payload["status"], "FAULTS_DETECTED")
            self.assertFalse(payload["clean"])
            self.assertEqual(payload["source_verdicts"]["kernel"], "fault")
            self.assertEqual(payload["source_verdicts"]["edgetpu"], "fault")
            self.assertEqual(payload["domain_verdicts"]["edgetpu"], "fault")
            self.assertEqual(payload["domain_verdicts"]["freesched"], "clean")
            self.assertEqual(payload["signature_matches"]["counts_by_id"], {"edgetpu_fw_crash": 1})

            recorded_tables = {t["domain"]: (t["version"], t["sha256"]) for t in payload["signature_tables"]}
            self.assertEqual(recorded_tables["edgetpu"], ("1.2.0", self.sig_sha256))
            self.assertEqual(recorded_tables["freesched"], ("0.3.0", extra_sha))

            # Also verify `faults wrap --signatures ...`
            wrap_adb = FakeFaultsAdb(boot_id=c["boot_id"], kmsg=c["before_kmsg"])
            orig_shell = wrap_adb.shell

            def mutating_shell(*args: str, timeout: float = 15) -> str:
                if "run_ok" in " ".join(args):
                    wrap_adb.kmsg = c["after_kmsg"]
                    return "done\n"
                return orig_shell(*args, timeout=timeout)

            wrap_adb.shell = mutating_shell  # type: ignore[method-assign]
            wrap_buf = io.StringIO()
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
                mock_adb_cls.return_value.resolve.return_value = wrap_adb
                with contextlib.redirect_stdout(wrap_buf):
                    rc_wrap = cli_main(
                        ["faults", "wrap", "--signatures", str(EDGETPU_SIG_FIXTURE), "--json", "--", "run_ok"]
                    )
            self.assertEqual(rc_wrap, 3)
            wrap_payload = json.loads(wrap_buf.getvalue())
            self.assertFalse(wrap_payload["ok"])
            self.assertEqual(wrap_payload["diff"]["domain_verdicts"]["edgetpu"], "fault")

    def test_signature_loader_rejects_executable_fields_and_bad_regex(self):
        with self.assertRaises(FaultsError) as ctx_code:
            load_signature_table(
                {
                    "version": "1.0",
                    "signatures": [{"id": "x", "source": "kernel", "regex": "foo", "callable": "os.system"}],
                }
            )
        self.assertIn("forbidden", str(ctx_code.exception))

        with self.assertRaises(FaultsError):
            load_signature_table(
                {
                    "version": "1.0",
                    "signatures": [{"id": "x", "source": "kernel", "regex": "[unclosed"}],
                }
            )


if __name__ == "__main__":
    unittest.main()
