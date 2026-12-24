"""Unit tests for the opt-in boot-milestone tracker (synthetic data only)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from phonelab.adb import AdbError
from phonelab.driver_stats import DRIVER_STATS_TAG, DriverStatsCorrelator
from phonelab.faults import find_process_exit_ns
from phonelab.telemetry import BOOT_STAGES, BootMilestoneTracker, TelemetryError, run_telemetry
from tests.test_driver_stats import _make_payload

PKG = "com.example.synthetic"
PID = 4242
S = 1_000_000_000
START_NS = 100 * S
LAYER = f"SurfaceView[{PKG}/{PKG}.Main](BLAST)#7"
LOADER = r"/libsynthloader\.so$"
ICD = r"/libsynthicd\.so$"
LOADER_PATH = f"/data/data/{PKG}/files/libsynthloader.so"
ICD_PATH = f"/data/data/{PKG}/files/libsynthicd.so"
VENDOR_PATH = "/vendor/lib64/hw/vulkan.adreno.so"
OTHER_PATH = "/system/lib64/libc.so"


def _maps(*paths):
    return "\n".join(f"{0x70000000 + i * 0x1000:08x}-{0x70001000 + i * 0x1000:08x} r-xp 0 fd:01 9 {p}"
                     for i, p in enumerate(paths))


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, secs):
        self.now += secs


class BootAdb:
    """Scripted device whose state is a function of the elapsed host time."""

    serial = "SYNTH-SERIAL"

    def __init__(self, clock, *, pid=lambda t: PID, maps=lambda t: (LOADER_PATH, ICD_PATH), frames=lambda t: (),
                 driver=lambda t: (), exit_log=lambda t: "", clock_ok=True, ps_ok=True, layer=LAYER):
        self.clock, self.pid, self.maps, self.frames = clock, pid, maps, frames
        self.driver, self.exit_log, self.clock_ok, self.ps_ok, self.layer = driver, exit_log, clock_ok, ps_ok, layer
        self.calls = []

    def shell(self, *args, timeout=None):
        self.calls.append(args)
        t = self.clock.now
        if args[:2] == ("ps", "-A"):
            if not self.ps_ok:
                raise AdbError("ps failed")
            if args[-1] != "PID,PPID,UID,USER,RSS,NAME,ARGS":
                return ""
            rows = ["PID PPID UID USER RSS NAME ARGS", "1 0 0 root 100 init init"]
            if self.pid(t) is not None:
                rows.append(f"{self.pid(t)} 1 10123 u0_a123 2048 {PKG} {PKG}")
            return "\n".join(rows)
        if args[0] == "run-as" or args[0] == "cat" and str(args[1]).endswith("/maps"):
            paths = self.maps(t)
            if paths is None:
                raise AdbError("permission denied")
            return _maps(*paths)
        if args[:3] == ("dumpsys", "SurfaceFlinger", "--list"):
            return self.layer
        if args[:3] == ("dumpsys", "SurfaceFlinger", "--latency"):
            if len(args) < 4:
                return ""
            return "\n".join(["16666666"] + [f"{ns} {ns} {ns}" for ns in self.frames(t)])
        if args[0] == "logcat":
            if f"{DRIVER_STATS_TAG}:I" in args:
                return "\n".join(f"{START_NS // S + 1}.000000  {PID}  {PID} I {DRIVER_STATS_TAG}: {row}"
                                 for row in self.driver(t))
            if "Zygote:I" in args:
                return self.exit_log(t)
            if args[-2:] == ("-t", "5") and self.clock_ok:
                return f"{START_NS // S}.000000  1  1 I Synth: tick"
            return ""
        return ""


def _tracker(**kwargs):
    kwargs.setdefault("loader_pattern", LOADER)
    kwargs.setdefault("icd_pattern", ICD)
    kwargs.setdefault("timeout_s", 5.0)
    return BootMilestoneTracker(PKG, **kwargs)


def _reasons(summary):
    return {u["milestone"]: u["reason"] for u in summary["unobserved"]}


def _unavailable(summary):
    return {u["source"]: u["reason"] for u in summary["unavailable_sources"]}


def _names(summary):
    return [e["milestone"] for e in summary["events"]]


class TrackerTests(unittest.TestCase):
    def test_full_healthy_sequence(self):
        t = _tracker()
        t.start(10.0)
        for i, (stage, source) in enumerate(
            zip(BOOT_STAGES, ("ps", "proc_maps", "proc_maps", "driver_stats", "surfaceflinger"))
        ):
            self.assertTrue(t.confirm(stage, source=source, now_s=10.5 + i * 0.5))
        out = t.summary()
        self.assertEqual(_names(out), list(BOOT_STAGES))
        self.assertEqual([e["observed_s"] for e in out["events"]], [0.5, 1.0, 1.5, 2.0, 2.5])
        self.assertEqual({e["confidence"] for e in out["events"]}, {"confirmed"})
        self.assertEqual((out["last_confirmed"], out["next_unobserved"]), ("first_frame", None))
        self.assertEqual(out["termination_reason"], "completed")
        self.assertFalse(t.check_timeout(1000.0))
        self.assertEqual(t.summary(), out)

    def test_pre_driver_hang_times_out(self):
        t = _tracker()
        t.start(0.0)
        t.confirm("process_seen", source="ps", now_s=0.1)
        t.confirm("loader_seen", source="proc_maps", now_s=0.2)
        self.assertFalse(t.check_timeout(4.9))
        self.assertIsNone(t.summary()["termination_reason"])
        self.assertTrue(t.check_timeout(5.0))
        out = t.summary()
        self.assertEqual(out["last_confirmed"], "loader_seen")
        self.assertEqual(out["next_unobserved"], "icd_seen")
        self.assertEqual(out["termination_reason"], "timeout")
        self.assertEqual({u["confidence"] for u in out["unobserved"]}, {"indeterminate"})
        self.assertIn("not proof", out["note"])

    def test_evidence_after_the_deadline_or_a_terminal_event_is_ignored(self):
        t = _tracker()
        t.start(0.0)
        self.assertFalse(t.confirm("process_seen", source="ps", now_s=5.0))
        self.assertFalse(t.confirm("exit", source="ps", now_s=5.1))
        self.assertEqual(_names(t.summary()), ["timeout"])

    def test_a_gap_is_never_filled_in_by_a_later_milestone(self):
        t = _tracker()
        t.start(0.0)
        t.confirm("first_frame", source="surfaceflinger", now_s=1.0)
        out = t.summary()
        self.assertEqual([u["milestone"] for u in out["unobserved"]], list(BOOT_STAGES[:-1]))
        self.assertEqual({u["confidence"] for u in out["unobserved"]}, {"indeterminate"})

    def test_free_text_is_rejected_without_being_echoed(self):
        secret = _maps(ICD_PATH)
        t = _tracker()
        t.start(0.0)
        for call in (
            lambda: t.confirm(secret, source="ps", now_s=0),
            lambda: t.confirm("icd_seen", source=secret, now_s=0),
            lambda: t.confirm("icd_seen", source="proc_maps", now_s=0, device_mono_ns=secret),
            lambda: t.confirm("process_seen", source="driver_stats", now_s=0),
            lambda: t.mark_source(secret),
            lambda: t.mark_source("proc_maps", secret),
        ):
            with self.assertRaises(TelemetryError) as cm:
                call()
            self.assertNotIn("libsynthicd", str(cm.exception))
        self.assertEqual(t.summary()["events"], [])

    def test_constructor_and_single_use_validation(self):
        for bad in ("", "nodots", "com.example.synthetic;id"):
            with self.assertRaises(TelemetryError):
                BootMilestoneTracker(bad)
        for bad in (0, -1, float("nan"), float("inf")):
            with self.assertRaises(TelemetryError):
                BootMilestoneTracker(PKG, timeout_s=bad)
        t = _tracker()
        with self.assertRaises(TelemetryError):
            t.check_timeout(1.0)
        t.start(0.0)
        with self.assertRaises(TelemetryError):
            t.start(1.0)


class HelperTests(unittest.TestCase):
    def test_process_exit_needs_a_completed_exit_of_that_pid_in_session(self):
        def line(sec, msg):
            return f"{sec}.500000  900  901 I {msg}"

        died = f"ActivityManager: Process {PKG} (pid {PID}) has died: fg TOP"
        find = lambda *ls: find_process_exit_ns("\n".join(ls), PKG, PID, since_ns=START_NS)  # noqa: E731
        self.assertEqual(find(line(101, died)), 101 * S + S // 2)
        self.assertEqual(find(line(102, f"Zygote  : Process {PID} exited due to signal 9 (Killed)")), 102 * S + S // 2)
        self.assertIsNone(find(line(99, died)))
        self.assertIsNone(find(line(101, f"ActivityManager: Killing {PID}:{PKG}/u0a123 (adj 0): stop")))
        self.assertIsNone(find(line(101, f"ActivityManager: Process {PKG} (pid {PID}1) has died: fg TOP")))
        self.assertIsNone(find(line(101, f"ActivityManager: Process {PKG}.other (pid {PID}) has died: fg TOP")))

    def test_first_activity_keeps_the_earliest_rows(self):
        c = DriverStatsCorrelator(session_start_mono_ns=START_NS)
        for seq, submits in ((1, 0), (2, 3), (3, 9)):
            c.ingest_line(_make_payload(pid=PID, seq=seq, mono_ns=START_NS + seq, submit_count=submits))
        self.assertEqual(c.first_activity([PID, 7]),
                         {"first_row_mono_ns": START_NS + 1, "first_submit_mono_ns": START_NS + 2})
        self.assertEqual(c.first_activity([7]), {"first_row_mono_ns": None, "first_submit_mono_ns": None})


class RunTelemetryTests(unittest.TestCase):
    def _run(self, *, tracker=None, duration_s=6.0, driver_stats=True, surface_layer=None, **device):
        clock = Clock()
        adb = BootAdb(clock, **device)
        tracker = tracker or _tracker()
        with tempfile.TemporaryDirectory() as td:
            result = run_telemetry(
                adb, out_dir=td, package=PKG, duration_s=duration_s, stall_sec=1000.0, no_screenshot=True,
                enable_driver_stats=driver_stats, boot_tracker=tracker, surface_layer=surface_layer,
                time_fn=clock, sleep_fn=clock.sleep, wall_time_fn=lambda: 1_734_739_200.0 + clock.now,
            )
            timeline = [json.loads(ln) for ln in (Path(td) / "timeline.jsonl").read_text().splitlines()]
        out = result["boot_milestones"]
        self.assertEqual(timeline[-1]["boot_milestones"], out)
        blob = json.dumps([r["boot_milestones"] for r in timeline])
        for leak in (PKG, "/lib", ".so", "r-xp", str(PID), "SYNTH", "ActivityManager"):
            self.assertNotIn(leak, blob)
        self.assertFalse(any("su" in call for call in adb.calls))
        return out, adb

    def test_healthy_boot(self):
        out, _ = self._run(
            pid=lambda t: PID if t >= 1 else None,
            maps=lambda t: (OTHER_PATH,) if t < 2 else (LOADER_PATH,) if t < 3 else (LOADER_PATH, ICD_PATH),
            driver=lambda t: [_make_payload(pid=PID, seq=1, mono_ns=START_NS + 4 * S, submit_count=1)] if t >= 4 else [],
            frames=lambda t: [START_NS + int(4.5 * S)] if t >= 4.5 else [],
        )
        self.assertEqual(_names(out), list(BOOT_STAGES))
        self.assertEqual([e["source"] for e in out["events"]],
                         ["ps", "proc_maps", "proc_maps", "driver_stats", "surfaceflinger"])
        self.assertEqual(out["events"][-1]["device_mono_ns"], START_NS + int(4.5 * S))
        self.assertEqual((out["termination_reason"], out["unobserved"]), ("completed", []))
        self.assertEqual(out["unavailable_sources"], [])

    def test_pre_driver_hang(self):
        out, _ = self._run(maps=lambda t: (LOADER_PATH,))
        self.assertEqual(_names(out), ["process_seen", "loader_seen", "timeout"])
        self.assertEqual((out["last_confirmed"], out["next_unobserved"]), ("loader_seen", "icd_seen"))
        self.assertEqual(out["termination_reason"], "timeout")
        self.assertEqual(_reasons(out)["icd_seen"], "not_observed")
        self.assertEqual(_unavailable(out), {"driver_stats": "no_rows_for_process"})

    def test_denied_maps_and_missing_driver_tag_are_unavailable(self):
        out, _ = self._run(maps=lambda t: None, driver_stats=False)
        self.assertEqual(_names(out), ["process_seen", "timeout"])
        self.assertEqual(_unavailable(out), {"proc_maps": "access_denied", "driver_stats": "not_enabled"})
        self.assertEqual({u["confidence"] for u in out["unobserved"]}, {"indeterminate"})
        for stage in ("loader_seen", "icd_seen", "graphics_seen"):
            self.assertEqual(_reasons(out)[stage], "source_unavailable")

    def test_stripped_library_with_readable_maps_stays_indeterminate(self):
        out, _ = self._run(maps=lambda t: (OTHER_PATH,))
        self.assertEqual(_reasons(out)["loader_seen"], "not_observed")
        self.assertEqual({u["confidence"] for u in out["unobserved"]}, {"indeterminate"})

    def test_system_driver_does_not_confirm_the_expected_icd(self):
        out, _ = self._run(maps=lambda t: (LOADER_PATH, VENDOR_PATH))
        self.assertEqual(out["last_confirmed"], "loader_seen")
        self.assertEqual(_reasons(out)["icd_seen"], "fallback_mapped")
        out, _ = self._run(maps=lambda t: (LOADER_PATH, ICD_PATH, VENDOR_PATH))
        self.assertEqual(_reasons(out)["icd_seen"], "contradictory_mapping")

    def test_no_patterns_means_maps_are_never_read(self):
        out, adb = self._run(tracker=_tracker(loader_pattern=None, icd_pattern=None))
        self.assertEqual(_unavailable(out)["proc_maps"], "not_configured")
        self.assertEqual(_reasons(out)["loader_seen"], "no_pattern")
        self.assertFalse(any(str(a).endswith("/maps") for call in adb.calls for a in call))

    def test_exit_is_seen_from_ps_and_from_the_log(self):
        out, _ = self._run(pid=lambda t: PID if t < 2 else None)
        self.assertEqual((out["termination_reason"], out["events"][-1]["source"]), ("exit", "ps"))
        died = f"102.000000  900  901 I ActivityManager: Process {PKG} (pid {PID}) has died: fg TOP"
        out, _ = self._run(exit_log=lambda t: died if t >= 2 else "")
        self.assertEqual((out["termination_reason"], out["events"][-1]["source"]), ("exit", "logcat"))
        self.assertEqual(out["events"][-1]["device_mono_ns"], 102 * S)

    def test_frame_from_a_relaunch_is_not_credited_to_the_dead_process(self):
        out, _ = self._run(pid=lambda t: PID if t < 2 else PID + 1,
                           frames=lambda t: [START_NS + 2 * S] if t >= 2 else [])
        self.assertEqual(out["termination_reason"], "exit")
        self.assertNotIn("first_frame", _names(out))

    def test_failed_ps_is_unavailable_not_an_exit(self):
        out, _ = self._run(ps_ok=False)
        self.assertEqual(_names(out), ["timeout"])
        self.assertEqual(_unavailable(out)["ps"], "query_failed")

    def test_frames_need_session_time_and_a_layer_of_the_target(self):
        out, _ = self._run(frames=lambda t: [START_NS - S])
        self.assertEqual(_reasons(out)["first_frame"], "not_observed")
        out, _ = self._run(frames=lambda t: [START_NS + S], clock_ok=False)
        self.assertEqual(_unavailable(out)["surfaceflinger"], "no_session_clock")
        self.assertNotIn("first_frame", _names(out))
        out, _ = self._run(frames=lambda t: [START_NS + S], surface_layer="SurfaceView[com.example.other/.Main]#1")
        self.assertEqual(_reasons(out)["first_frame"], "layer_not_attributable")

    def test_opt_in_only_and_package_must_match(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as td:
            kwargs = dict(out_dir=td, duration_s=0.0, no_screenshot=True, time_fn=clock, sleep_fn=clock.sleep)
            result = run_telemetry(BootAdb(clock), package=PKG, **kwargs)
            self.assertNotIn("boot_milestones", result)
            self.assertNotIn("boot_milestones", (Path(td) / "timeline.jsonl").read_text())
            for package in (None, "com.example.other"):
                with self.assertRaises(TelemetryError):
                    run_telemetry(BootAdb(clock), package=package, boot_tracker=_tracker(), **kwargs)


if __name__ == "__main__":
    unittest.main()
