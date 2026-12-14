"""Unit tests for phonelab.faults crash, kernel cursor, PVR, GPU wedge, and faults CLI."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from phonelab.__main__ import main as cli_main
from phonelab.adb import AdbError
from phonelab.faults import (
    capture_fault_snapshot,
    check_stuck_gpu,
    diff_fault_snapshots,
    parse_dmesg,
    parse_dropbox,
    parse_kmsg,
    parse_logcat_faults,
    parse_pvr_debug_dump,
    register_faults_cli,
)

FAKE_SERIAL = "9Z8Y7X6W5V4U"
FAKE_LAN = "198.51.100.77:5555"

LOGCAT_FAULTY = f"""12-13 12:00:01.100  1000  1001 E AndroidRuntime: FATAL EXCEPTION: main on {FAKE_SERIAL}
12-13 12:00:02.200  1000  1001 F libc    : Fatal signal 11 (SIGSEGV) from {FAKE_LAN}
12-13 12:00:03.300  1000  1001 E ActivityManager: ANR in com.example.demo
12-13 12:00:04.400  1000  1001 E Vulkan  : VK_ERROR_DEVICE_LOST
12-13 12:00:05.500  1000  1001 E PVR     : GPU fault HWR Fence timeout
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
        logcat: str = "12-13 12:00:00.000 100 100 I Tag: ok\n",
        dropbox: str = "Drop box contents: 0 entries\n",
        boot_id: str = "boot-uuid-1",
        kmsg: str = KMSG_BEFORE,
        dmesg: str = "",
        pvr: str = PVR_BEFORE,
        gpu_cur: str = "400000000",
        gpu_max: str = "850000000",
        gpu_min: str = "150000000",
        unrooted_deny: bool = False,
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

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>") if self.serial else text

    def shell(self, *args: str, timeout: float = 15) -> str:
        cmd = " ".join(args)
        if args[:2] == ("logcat", "-d"):
            return self.logcat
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


if __name__ == "__main__":
    unittest.main()
