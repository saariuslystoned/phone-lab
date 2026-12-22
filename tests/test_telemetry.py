"""Unit and replay tests for phonelab.telemetry."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from phonelab.__main__ import build_parser, main as cli_main
from phonelab.adb import AdbError, PNG_SIGNATURE
from phonelab.faults import load_signature_tables
from phonelab.telemetry import (
    INCIDENT_SCHEMA,
    TIMELINE_SCHEMA,
    FaultMarkerScanner,
    IncidentCaptureManager,
    PresentRingTracker,
    StallWatchdog,
    SurfaceLayerDiscoverer,
    TelemetryError,
    _format_telemetry_human,
    capture_incident_bundle,
    classify_heuristic_hint,
    compute_poll_interval_s,
    compute_thread_deltas,
    extract_driver_log_lines,
    filter_surface_candidates,
    parse_foreground_package,
    parse_package_uid,
    parse_ps_processes,
    parse_ps_threads,
    parse_screen_state,
    parse_surfaceflinger_frames,
    parse_surfaceflinger_list,
    run_telemetry,
)

FAKE_SERIAL = "1A2B3C4D5E6F"
FAKE_TCP = "198.51.100.42:5555"
FAKE_TLS = "adb-1A2B3C4D5E6F-_adb-tls-connect._tcp"
FAKE_PNG = PNG_SIGNATURE + b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"

LAYER_A = "SurfaceView[com.example.demo/com.example.demo.MainActivity](BLAST)#0"
LAYER_B = "SurfaceView[com.example.demo/com.example.demo.MainActivity](BLAST)#1"
LAYER_CONTAINER = "SurfaceView[com.example.demo/com.example.demo.MainActivity]#0"
LAYER_BG = "Background for SurfaceView[com.example.demo/com.example.demo.MainActivity](BLAST)#0"
LAYER_OTHER = "SurfaceView[com.example.other/com.example.other.MainActivity](BLAST)#0"

DUMPSYS_ACTIVITY_DEMO = """ACTIVITY MANAGER ACTIVITIES (dumpsys activity activities)
  topResumedActivity=ActivityRecord{1234abcd u0 com.example.demo/.MainActivity t42}
"""

DUMPSYS_ACTIVITY_OTHER = """ACTIVITY MANAGER ACTIVITIES (dumpsys activity activities)
  topResumedActivity=ActivityRecord{1234abcd u0 com.example.other/.HomeActivity t1}
"""

DUMPSYS_WINDOW_DEMO = """WINDOW MANAGER WINDOWS (dumpsys window windows)
  mCurrentFocus=Window{5678 u0 com.example.demo/com.example.demo.MainActivity}
  mAwake=true
  mScreenOnFully=true
"""

DUMPSYS_POWER_ON = """POWER MANAGER (dumpsys power)
  mWakefulness=Awake
  Display Power: state=ON
"""

DUMPSYS_POWER_OFF = """POWER MANAGER (dumpsys power)
  mWakefulness=Asleep
  Display Power: state=OFF
"""

MEMINFO_HEALTHY = """MemTotal:        8192000 kB
MemFree:         1024000 kB
MemAvailable:    4096000 kB
Buffers:          100000 kB
Cached:          2000000 kB
SwapTotal:       2097152 kB
SwapFree:        1900000 kB
"""

MEMINFO_LOW = """MemTotal:        8192000 kB
MemFree:           64000 kB
MemAvailable:     180000 kB
SwapTotal:       2097152 kB
SwapFree:          10000 kB
"""

THERMAL_SAMPLE = """Thermal Status: 1
Current temperatures from HAL:
  Temperature{mValue=41.5, mType=0, mName=CPU, mStatus=0}
  Temperature{mValue=31.0, mType=2, mName=battery, mStatus=0}
  Temperature{mValue=35.0, mType=3, mName=VIRTUAL-SKIN, mStatus=0}
"""

PS_PROCESSES_DEMO = """PID PPID RSS NAME ARGS
1 0 4096 init /system/bin/init
1000 1 512000 com.example.demo com.example.demo
1001 1000 64000 worker_helper /data/local/tmp/worker_helper
1002 1 128000 com.example.demo:gpu com.example.demo:gpu
2000 1 256000 com.example.other com.example.other
"""

PS_THREADS_HOT_1 = """PID TID S TIME NAME
1000 1000 S 00:00:10 main
1000 1010 R 00:00:20 RenderThread
1001 1011 S 00:00:05 worker_io
"""

PS_THREADS_HOT_2 = """PID TID S TIME NAME
1000 1000 S 00:00:10 main
1000 1010 R 00:00:21 RenderThread
1001 1011 S 00:00:05 worker_io
"""

PS_THREADS_IDLE_1 = """PID TID S TIME NAME
1000 1000 S 00:00:10 main
1000 1010 S 00:00:20 RenderThread
"""

PS_THREADS_IDLE_2 = """PID TID S TIME NAME
1000 1000 S 00:00:10 main
1000 1010 S 00:00:20 RenderThread
"""


def _make_latency_text(refresh_period_ns: int, timestamps_ns: list[int], *, include_sentinels: bool = False) -> str:
    lines = [str(refresh_period_ns)]
    for ts in timestamps_ns:
        desired = max(0, ts - 1_000_000)
        ready = max(0, ts - 500_000)
        lines.append(f"{desired}\t{ts}\t{ready}")
    if include_sentinels:
        lines.append("0\t0\t0")
        lines.append("1000000\t9223372036854775807\t1000500")
        lines.append("1000000\t2000000\t9223372036854775807")
        lines.append("bad line")
    return "\n".join(lines) + "\n"


class FakeClock:
    def __init__(self, start_mono: float = 0.0, start_wall: float = 1_734_739_200.0) -> None:
        self.mono = start_mono
        self.wall = start_wall

    def monotonic(self) -> float:
        return self.mono

    def time(self) -> float:
        return self.wall

    def sleep(self, secs: float) -> None:
        self.mono += max(0.0, float(secs))
        self.wall += max(0.0, float(secs))


class ScriptedAdb:
    """Thread-safe scripted ADB mock for telemetry replay and unit tests."""

    def __init__(
        self,
        *,
        activity_out: str = DUMPSYS_ACTIVITY_DEMO,
        window_out: str = DUMPSYS_WINDOW_DEMO,
        power_out: str = DUMPSYS_POWER_ON,
        layers: list[str] | None = None,
        latency_by_layer: dict[str, list[str] | str] | None = None,
        ps_out: str = PS_PROCESSES_DEMO,
        ps_threads_seq: list[str] | None = None,
        meminfo_out: str = MEMINFO_HEALTHY,
        thermal_out: str = THERMAL_SAMPLE,
        logcat_out: str = "12-20 18:00:00.000  1000  1010 W Vulkan: queue wait slow\n12-20 18:00:00.100  1000  1010 I App: frame tick\n",
        crash_out: str = "--------- beginning of crash\n",
        dumpsys_package_out: str = "",
        screenshot_bytes: bytes | None = FAKE_PNG,
        fail_all: bool = False,
        threads_unreadable: bool = False,
    ) -> None:
        self.serial = FAKE_SERIAL
        self.model = "Synth Phone"
        self.tag = "synth-phone"
        self.activity_out = activity_out
        self.window_out = window_out
        self.power_out = power_out
        self.layers = list(layers) if layers is not None else [LAYER_A, LAYER_BG, LAYER_OTHER]
        self.latency_by_layer: dict[str, list[str] | str] = dict(latency_by_layer or {})
        self.ps_out = ps_out
        self.ps_threads_seq = list(ps_threads_seq) if ps_threads_seq is not None else [PS_THREADS_HOT_1, PS_THREADS_HOT_2]
        self.meminfo_out = meminfo_out
        self.thermal_out = thermal_out
        self.logcat_out = logcat_out
        self.crash_out = crash_out
        self.dumpsys_package_out = dumpsys_package_out
        self.screenshot_bytes = screenshot_bytes
        self.fail_all = fail_all
        self.threads_unreadable = threads_unreadable
        self.calls: list[tuple[tuple[str, ...], float]] = []
        self._lock = threading.Lock()
        self._lat_idx: dict[str, int] = {}
        self._thread_idx = 0
        self.on_shell_hook = None

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>") if self.serial else text

    def shell(self, *args: str, timeout: float = 15) -> str:
        with self._lock:
            self.calls.append((args, timeout))
            hook = self.on_shell_hook
            fail_all = self.fail_all
        if hook is not None:
            res = hook(args, timeout)
            if res is not None:
                return res
        if fail_all:
            raise AdbError(f"adb: device '{self.serial}' offline at {FAKE_TCP}")

        if args[:3] == ("dumpsys", "activity", "activities"):
            return self.activity_out
        if args[:2] == ("dumpsys", "window"):
            return self.window_out
        if args[:2] == ("dumpsys", "power"):
            return self.power_out
        if args[:2] == ("dumpsys", "package"):
            return self.dumpsys_package_out
        if args[:3] == ("dumpsys", "SurfaceFlinger", "--list"):
            return "\n".join(self.layers) + ("\n" if self.layers else "")
        if args[:3] == ("dumpsys", "SurfaceFlinger", "--latency"):
            raw_layer = args[3].strip("'\"") if len(args) > 3 else ""
            with self._lock:
                entry = self.latency_by_layer.get(raw_layer)
                if isinstance(entry, list):
                    idx = min(self._lat_idx.get(raw_layer, 0), len(entry) - 1) if entry else 0
                    self._lat_idx[raw_layer] = idx + 1
                    return entry[idx] if entry else ""
                if isinstance(entry, str):
                    return entry
            return ""
        if args[:2] == ("ps", "-A"):
            return self.ps_out
        if args[:2] == ("ps", "-T"):
            if self.threads_unreadable:
                raise AdbError("ps -T permission denied")
            with self._lock:
                if not self.ps_threads_seq:
                    return ""
                idx = min(self._thread_idx, len(self.ps_threads_seq) - 1)
                self._thread_idx += 1
                return self.ps_threads_seq[idx]
        if args[:2] == ("cat", "/proc/meminfo"):
            return self.meminfo_out
        if args[:2] == ("dumpsys", "thermalservice"):
            return self.thermal_out
        if args[:4] == ("logcat", "-b", "crash", "-d"):
            return self.crash_out
        if args[:2] == ("logcat", "-d"):
            return self.logcat_out
        return ""

    def exec_out(self, *args: str, timeout: float = 30) -> bytes:
        with self._lock:
            self.calls.append((("exec-out",) + args, timeout))
        if self.fail_all or self.screenshot_bytes is None:
            return b""
        return self.screenshot_bytes


class DiscoveryAndParsingTests(unittest.TestCase):
    def test_foreground_package_and_screen_state_parsers(self):
        self.assertEqual(parse_foreground_package(DUMPSYS_ACTIVITY_DEMO), "com.example.demo")
        self.assertEqual(parse_foreground_package("", DUMPSYS_WINDOW_DEMO), "com.example.demo")
        self.assertIsNone(parse_foreground_package("nothing here", "also empty"))

        self.assertEqual(parse_screen_state(DUMPSYS_POWER_ON), "on")
        self.assertEqual(parse_screen_state(DUMPSYS_POWER_OFF), "off")
        self.assertEqual(parse_screen_state("Display Power: state=DOZE"), "off")
        self.assertEqual(parse_screen_state("mScreenOnFully=true"), "on")
        self.assertEqual(parse_screen_state("mAwake=false"), "off")
        self.assertEqual(parse_screen_state(""), "unknown")

    def test_filter_surface_candidates_ignores_helpers_and_orders_blast_first(self):
        layers = [
            "com.example.demo/com.example.demo.MainActivity#0",
            LAYER_BG,
            "Bounds for SurfaceView[com.example.demo/com.example.demo.MainActivity](BLAST)#0",
            LAYER_CONTAINER,
            LAYER_A,
            LAYER_OTHER,
        ]
        cands = filter_surface_candidates(layers, "com.example.demo")
        self.assertEqual(cands, [LAYER_A, LAYER_CONTAINER])

    def test_auto_discovery_picks_advancing_candidate_and_reports_ambiguous_or_unavailable(self):
        # Multiple candidates: Poll 1 establishes baseline -> ambiguous; Poll 2 LAYER_B advances -> active.
        adb = ScriptedAdb(
            layers=[LAYER_A, LAYER_B],
            latency_by_layer={
                LAYER_A: [
                    _make_latency_text(16_666_666, [1_000_000_000, 1_016_666_666]),
                    _make_latency_text(16_666_666, [1_000_000_000, 1_016_666_666]),
                ],
                LAYER_B: [
                    _make_latency_text(16_666_666, [2_000_000_000, 2_016_666_666]),
                    _make_latency_text(16_666_666, [2_000_000_000, 2_016_666_666, 2_033_333_332]),
                ],
            },
        )
        disc = SurfaceLayerDiscoverer()
        r1 = disc.resolve(adb, package="com.example.demo")
        self.assertEqual(r1["layer_status"], "ambiguous")
        self.assertIsNone(r1["layer"])

        r2 = disc.resolve(adb, package="com.example.demo")
        self.assertEqual(r2["layer_status"], "active")
        self.assertEqual(r2["layer"], LAYER_B)
        self.assertEqual(r2["measurement_epoch"], 1)

        # Two simultaneously advancing candidates remain ambiguous.
        adb_both = ScriptedAdb(
            layers=[LAYER_A, LAYER_B],
            latency_by_layer={
                LAYER_A: [
                    _make_latency_text(16_666_666, [1_000_000_000]),
                    _make_latency_text(16_666_666, [1_016_666_666]),
                ],
                LAYER_B: [
                    _make_latency_text(16_666_666, [2_000_000_000]),
                    _make_latency_text(16_666_666, [2_016_666_666]),
                ],
            },
        )
        disc_both = SurfaceLayerDiscoverer()
        self.assertEqual(disc_both.resolve(adb_both, package="com.example.demo")["layer_status"], "ambiguous")
        self.assertEqual(disc_both.resolve(adb_both, package="com.example.demo")["layer_status"], "ambiguous")

        # Zero candidates -> unavailable.
        adb_none = ScriptedAdb(layers=[LAYER_OTHER])
        disc_none = SurfaceLayerDiscoverer()
        r_none = disc_none.resolve(adb_none, package="com.example.demo")
        self.assertEqual(r_none["layer_status"], "unavailable")
        self.assertIsNone(r_none["layer"])

    def test_manual_override_reports_manual_and_unavailable_on_error(self):
        adb = ScriptedAdb(
            layers=[],
            latency_by_layer={LAYER_A: _make_latency_text(16_666_666, [1_000_000_000])},
        )
        disc = SurfaceLayerDiscoverer(manual_layer=LAYER_A)
        res = disc.resolve(adb, package="com.example.demo")
        self.assertEqual(res["layer_status"], "manual")
        self.assertEqual(res["layer"], LAYER_A)
        self.assertTrue(res["manual_override"])

        adb.fail_all = True
        res_fail = disc.resolve(adb, package="com.example.demo")
        self.assertEqual(res_fail["layer_status"], "unavailable")
        self.assertFalse(res_fail["adb_ok"])

    def test_layer_disappearance_and_replacement_increments_measurement_epoch(self):
        adb = ScriptedAdb(
            layers=[LAYER_A],
            latency_by_layer={
                LAYER_A: _make_latency_text(16_666_666, [1_000_000_000, 1_016_666_666]),
                LAYER_B: _make_latency_text(16_666_666, [3_000_000_000, 3_016_666_666]),
            },
        )
        disc = SurfaceLayerDiscoverer()
        r1 = disc.resolve(adb, package="com.example.demo")
        self.assertEqual(r1["layer"], LAYER_A)
        self.assertEqual(r1["measurement_epoch"], 1)

        # Layer A disappears and Layer B takes over -> epoch increments to 2.
        adb.layers = [LAYER_B]
        r2 = disc.resolve(adb, package="com.example.demo")
        self.assertEqual(r2["layer"], LAYER_B)
        self.assertEqual(r2["layer_status"], "active")
        self.assertEqual(r2["measurement_epoch"], 2)
        self.assertTrue(r2["epoch_changed"])

        # Steady state keeps epoch at 2.
        r3 = disc.resolve(adb, package="com.example.demo")
        self.assertEqual(r3["measurement_epoch"], 2)
        self.assertFalse(r3["epoch_changed"])

        # Layer B disappears with no immediate replacement -> epoch increments to 3, then binds Layer A on epoch 3.
        adb.layers = []
        r4 = disc.resolve(adb, package="com.example.demo")
        self.assertEqual(r4["layer_status"], "unavailable")
        self.assertEqual(r4["measurement_epoch"], 3)
        self.assertTrue(r4["epoch_changed"])

        adb.layers = [LAYER_A]
        r5 = disc.resolve(adb, package="com.example.demo")
        self.assertEqual(r5["layer"], LAYER_A)
        self.assertEqual(r5["measurement_epoch"], 3)

    def test_sibling_layer_switch_increments_measurement_epoch(self):
        adb = ScriptedAdb(
            layers=[LAYER_A, LAYER_B],
            latency_by_layer={
                LAYER_A: [
                    _make_latency_text(16_666_666, [1_000_000_000]),
                    _make_latency_text(16_666_666, [1_016_666_666]),
                    _make_latency_text(16_666_666, [1_016_666_666]),  # frozen
                    _make_latency_text(16_666_666, [1_016_666_666]),  # frozen
                ],
                LAYER_B: [
                    _make_latency_text(16_666_666, [2_000_000_000]),
                    _make_latency_text(16_666_666, [2_000_000_000]),
                    _make_latency_text(16_666_666, [2_016_666_666]),  # starts advancing
                    _make_latency_text(16_666_666, [2_033_333_332]),  # advances again
                ],
            },
        )
        disc = SurfaceLayerDiscoverer()
        self.assertEqual(disc.resolve(adb, package="com.example.demo")["layer_status"], "ambiguous")
        r_bound = disc.resolve(adb, package="com.example.demo")
        self.assertEqual(r_bound["layer"], LAYER_A)
        self.assertEqual(r_bound["measurement_epoch"], 1)

        # LAYER_A freezes while LAYER_B advances past its previously recorded baseline -> switches immediately.
        r_switched = disc.resolve(adb, package="com.example.demo", allow_switch_probe=True)
        self.assertEqual(r_switched["layer"], LAYER_B)
        self.assertEqual(r_switched["layer_status"], "active")
        self.assertEqual(r_switched["measurement_epoch"], 2)
        self.assertTrue(r_switched["epoch_changed"])

        # Subsequent poll on LAYER_B stays at epoch 2.
        r_steady = disc.resolve(adb, package="com.example.demo", allow_switch_probe=True)
        self.assertEqual(r_steady["layer"], LAYER_B)
        self.assertEqual(r_steady["measurement_epoch"], 2)
        self.assertFalse(r_steady["epoch_changed"])

    def test_three_layer_surfaceview_prefers_advancing_blast_and_unwraps_requested_layer_state(self):
        raw_list = "\n".join(
            [
                "RequestedLayerState{a1b2c3d SurfaceView[com.example.demo/com.example.demo.MainActivity](BLAST)#19688 parentId=19687}",
                "RequestedLayerState{a1b2c3d SurfaceView[com.example.demo/com.example.demo.MainActivity]#19687 parentId=19686 relativeParentId=19610 z=-2}",
                "RequestedLayerState{Background for a1b2c3d SurfaceView[com.example.demo/com.example.demo.MainActivity]#19689 parentId=19687 relativeParentId=19610 z=-2147483648}",
                "Background#42 SurfaceView[com.example.demo/com.example.demo.MainActivity](BLAST)#42",
                f"RequestedLayerState{{{LAYER_OTHER} parentId=10}}",
            ]
        )
        blast_name = "a1b2c3d SurfaceView[com.example.demo/com.example.demo.MainActivity](BLAST)#19688"
        wrapper_name = "a1b2c3d SurfaceView[com.example.demo/com.example.demo.MainActivity]#19687"
        parsed_list = parse_surfaceflinger_list(raw_list)
        self.assertIn(blast_name, parsed_list)
        self.assertIn(wrapper_name, parsed_list)

        cands = filter_surface_candidates(parsed_list, "com.example.demo")
        self.assertEqual(cands, [blast_name, wrapper_name])

        # Also works when raw RequestedLayerState lines are passed directly to filter_surface_candidates.
        self.assertEqual(filter_surface_candidates(raw_list.splitlines(), "com.example.demo"), [blast_name, wrapper_name])

        # Even if both (BLAST) and wrapper SurfaceView advance, prefer the active (BLAST) layer.
        adb_3layer = ScriptedAdb(
            layers=raw_list.splitlines(),
            latency_by_layer={
                blast_name: [
                    _make_latency_text(16_666_666, [1_000_000_000]),
                    _make_latency_text(16_666_666, [1_016_666_666]),
                ],
                wrapper_name: [
                    _make_latency_text(16_666_666, [1_000_000_000]),
                    _make_latency_text(16_666_666, [1_016_666_666]),
                ],
            },
        )
        disc = SurfaceLayerDiscoverer()
        r1 = disc.resolve(adb_3layer, package="com.example.demo")
        self.assertEqual(r1["layer_status"], "ambiguous")
        self.assertEqual(r1["candidates"], [blast_name, wrapper_name])

        r2 = disc.resolve(adb_3layer, package="com.example.demo")
        self.assertEqual(r2["layer_status"], "active")
        self.assertEqual(r2["layer"], blast_name)
        self.assertEqual(r2["measurement_epoch"], 1)

        # Two genuinely distinct (BLAST) layers both advancing MUST remain ambiguous.
        adb_two_blast = ScriptedAdb(
            layers=[LAYER_A, LAYER_B, LAYER_CONTAINER, LAYER_BG],
            latency_by_layer={
                LAYER_A: [
                    _make_latency_text(16_666_666, [1_000_000_000]),
                    _make_latency_text(16_666_666, [1_016_666_666]),
                ],
                LAYER_B: [
                    _make_latency_text(16_666_666, [2_000_000_000]),
                    _make_latency_text(16_666_666, [2_016_666_666]),
                ],
                LAYER_CONTAINER: [
                    _make_latency_text(16_666_666, [1_000_000_000]),
                    _make_latency_text(16_666_666, [1_016_666_666]),
                ],
            },
        )
        disc_two = SurfaceLayerDiscoverer()
        self.assertEqual(disc_two.resolve(adb_two_blast, package="com.example.demo")["layer_status"], "ambiguous")
        self.assertEqual(disc_two.resolve(adb_two_blast, package="com.example.demo")["layer_status"], "ambiguous")


class PresentRingAndScalingTests(unittest.TestCase):
    def test_deduplication_sentinel_rejection_and_ring_truncation(self):
        step = 16_666_666
        base = 10_000_000_000
        ring1 = [base + i * step for i in range(127)]
        ring2 = [base + i * step for i in range(30, 157)]  # 97 overlap + 30 new
        ring3 = [base + i * step for i in range(300, 427)]  # oldest jumped past last_present_ns -> truncated

        tracker = PresentRingTracker()
        s1 = tracker.ingest(_make_latency_text(step, ring1, include_sentinels=True))
        self.assertTrue(s1["readable"])
        self.assertEqual(s1["new_presents"], 127)
        self.assertEqual(s1["rejected_frames"], 4)
        self.assertFalse(s1["ring_truncated"])
        self.assertEqual(s1["last_present_ns"], ring1[-1])

        s2 = tracker.ingest(_make_latency_text(step, ring2, include_sentinels=True))
        self.assertEqual(s2["new_presents"], 30)
        self.assertFalse(s2["ring_truncated"])
        self.assertEqual(len(s2["deltas_ms"]), 30)
        self.assertAlmostEqual(s2["deltas_ms"][0], step / 1e6, places=3)

        # Identical ring -> 0 new presents, not truncated.
        s2_dup = tracker.ingest(_make_latency_text(step, ring2))
        self.assertEqual(s2_dup["new_presents"], 0)
        self.assertEqual(s2_dup["deltas_ms"], [])
        self.assertFalse(s2_dup["ring_truncated"])

        # Truncated ring -> detected, and deltas do NOT include the giant jump across the lost gap.
        s3 = tracker.ingest(_make_latency_text(step, ring3))
        self.assertTrue(s3["ring_truncated"])
        self.assertEqual(s3["new_presents"], 127)
        self.assertEqual(len(s3["deltas_ms"]), 126)
        self.assertLess(max(s3["deltas_ms"]), 20.0)

        # Unreadable/empty latency -> unavailable (None, never 0).
        s_bad = tracker.ingest("")
        self.assertFalse(s_bad["readable"])
        self.assertIsNone(s_bad["new_presents"])
        self.assertIsNone(s_bad["ring_truncated"])

    def test_poll_interval_scales_for_60_90_120_hz(self):
        p60 = compute_poll_interval_s(60.0)
        p90 = compute_poll_interval_s(90.0)
        p120 = compute_poll_interval_s(120.0)

        self.assertLess(p120, p90)
        self.assertLess(p90, p60)
        self.assertLessEqual(p60, 1.0)
        # Every poll interval stays safely below half the 127-frame wrap window.
        for hz, poll_s in ((60.0, p60), (90.0, p90), (120.0, p120)):
            self.assertLess(poll_s, (127.0 / hz) * 0.5)
        self.assertEqual(compute_poll_interval_s(None), 0.5)


class ProcessThreadAndWatchdogTests(unittest.TestCase):
    def test_process_child_rss_and_thread_deltas(self):
        proc = parse_ps_processes(PS_PROCESSES_DEMO, "com.example.demo")
        self.assertEqual(proc["status"], "available")
        self.assertEqual(proc["pids"], [1000, 1001, 1002])
        self.assertEqual(proc["process_count"], 3)
        self.assertEqual(proc["rss_kb"], 512000 + 64000 + 128000)

        t1 = parse_ps_threads(PS_THREADS_HOT_1, target_pids={1000, 1001})
        t2 = parse_ps_threads(PS_THREADS_HOT_2, target_pids={1000, 1001})
        deltas = compute_thread_deltas(t1, t2)
        self.assertEqual(deltas[0]["name"], "RenderThread")
        self.assertEqual(deltas[0]["cpu_delta_ticks"], 100)

    def test_stall_watchdog_lifecycle_and_pause_conditions(self):
        wd = StallWatchdog(stall_sec=15.0, stall_followup_sec=60.0)

        # 1. Before first present: never_presented_s advances, watchdog stays unarmed and emits NO incident past 15s.
        for i in range(20):
            res = wd.update(
                dt_s=1.0,
                new_presents=0,
                presentation_available=True,
                foreground_status="foreground",
                screen_state="on",
                adb_ok=True,
                wall_time_s=1_734_739_200.0 + i,
            )
            self.assertFalse(res["state"]["armed"])
            self.assertEqual(res["triggers"], [])
        self.assertEqual(wd.never_presented_s, 20.0)
        self.assertIsNone(wd.no_present_s)

        # 2. First valid present arms the watchdog.
        res_arm = wd.update(
            dt_s=1.0,
            new_presents=3,
            presentation_available=True,
            foreground_status="foreground",
            screen_state="on",
            adb_ok=True,
            wall_time_s=1_734_739_221.0,
        )
        self.assertTrue(res_arm["state"]["armed"])
        self.assertEqual(res_arm["state"]["no_present_s"], 0.0)

        # 3. Stall for 10s, then pause on background, screen-off, and failed ADB query.
        for _ in range(10):
            r = wd.update(
                dt_s=1.0, new_presents=0, presentation_available=True,
                foreground_status="foreground", screen_state="on", adb_ok=True,
            )
            self.assertEqual(r["triggers"], [])
        self.assertEqual(wd.no_present_s, 10.0)

        for fg, scr, adb_ok, pres_ok, expected_reason in (
            ("background", "on", True, True, "background"),
            ("foreground", "off", True, True, "screen_off"),
            ("foreground", "on", False, False, "adb_unavailable"),
            ("foreground", "on", True, False, "presentation_unavailable"),
        ):
            r_pause = wd.update(
                dt_s=30.0,
                new_presents=0 if pres_ok else None,
                presentation_available=pres_ok,
                foreground_status=fg,
                screen_state=scr,
                adb_ok=adb_ok,
            )
            self.assertTrue(r_pause["state"]["paused"])
            self.assertEqual(r_pause["state"]["pause_reason"], expected_reason)
            self.assertEqual(r_pause["triggers"], [])
            self.assertEqual(wd.no_present_s, 10.0)

        # 4. Resume foreground + screen-on -> 5 more seconds hits 15s -> emits EXACTLY 1 initial incident.
        triggers_seen: list[dict] = []
        for step in range(55):  # takes no_present_s from 10s -> 65s
            r = wd.update(
                dt_s=1.0,
                new_presents=0,
                presentation_available=True,
                foreground_status="foreground",
                screen_state="on",
                adb_ok=True,
                wall_time_s=1_734_739_300.0 + step,
            )
            triggers_seen.extend(r["triggers"])

        self.assertEqual(len(triggers_seen), 2)
        self.assertEqual(triggers_seen[0]["stage"], "initial")
        self.assertEqual(triggers_seen[0]["no_present_s"], 15.0)
        self.assertEqual(triggers_seen[1]["stage"], "followup")
        self.assertEqual(triggers_seen[1]["no_present_s"], 60.0)
        self.assertEqual(triggers_seen[0]["episode_id"], triggers_seen[1]["episode_id"])

        # 5. Presents resume -> re-arms watchdog; subsequent 15s stall emits a NEW episode.
        r_resume = wd.update(
            dt_s=1.0, new_presents=5, presentation_available=True,
            foreground_status="foreground", screen_state="on", adb_ok=True,
        )
        self.assertIsNone(r_resume["state"]["episode_id"])
        self.assertFalse(r_resume["state"]["incident_emitted"])

        r_ep2 = wd.update(
            dt_s=15.0, new_presents=0, presentation_available=True,
            foreground_status="foreground", screen_state="on", adb_ok=True,
            wall_time_s=1_734_739_500.0,
        )
        self.assertEqual(len(r_ep2["triggers"]), 1)
        self.assertNotEqual(r_ep2["triggers"][0]["episode_id"], triggers_seen[0]["episode_id"])

    def test_heuristic_hints_are_neutral_and_cover_all_classes(self):
        h1, _ = classify_heuristic_hint(
            process_memory={"status": "available", "pids": []},
            thread_cpu_delta={"status": "unavailable"},
        )
        self.assertEqual(h1, "process_not_visible")

        h2, _ = classify_heuristic_hint(
            process_memory={"status": "available", "pids": [1000], "mem_total_kb": 8_192_000, "mem_available_kb": 180_000},
            thread_cpu_delta={"status": "unavailable"},
        )
        self.assertEqual(h2, "memory_pressure")

        h3, _ = classify_heuristic_hint(
            process_memory={"status": "available", "pids": [1000], "mem_total_kb": 8_192_000, "mem_available_kb": 4_000_000},
            thread_cpu_delta={"status": "available", "window_s": 1.0, "threads": [{"cpu_delta_ticks": 85}]},
        )
        self.assertEqual(h3, "hot_threads")

        h4, _ = classify_heuristic_hint(
            process_memory={"status": "available", "pids": [1000], "mem_total_kb": 8_192_000, "mem_available_kb": 4_000_000},
            thread_cpu_delta={"status": "available", "window_s": 1.0, "threads": [{"cpu_delta_ticks": 0}, {"cpu_delta_ticks": 1}]},
        )
        self.assertEqual(h4, "all_threads_idle")

        h5, _ = classify_heuristic_hint(
            process_memory={"status": "unavailable", "pids": None},
            thread_cpu_delta={"status": "unavailable"},
        )
        self.assertEqual(h5, "indeterminate")

    def test_same_uid_guest_child_threads_attributed_and_classified_hot(self):
        ps_uid_table = """PID PPID UID USER RSS NAME ARGS
1 0 0 root 4096 init /system/bin/init
500 1 1000 system 16000 system_server system_server
12929 1 10406 u0_a406 250000 com.example.launcher com.example.launcher
12970 12929 10406 u0_a406 12000 logcat logcat
16423 12929 10406 u0_a406 48000 start.exe start.exe
17325 1 10406 u0_a406 812000 guest_game.exe guest_game.exe
18000 1 10407 u0_a407 90000 other_app.exe other_app.exe
"""
        proc = parse_ps_processes(ps_uid_table, "com.example.launcher")
        self.assertEqual(proc["status"], "available")
        self.assertEqual(proc["app_uid"], 10406)
        self.assertEqual(proc["wrapper_pids"], [12929])
        self.assertEqual(proc["child_pids"], [12970, 16423, 17325])
        self.assertEqual(proc["pids"], [12929, 12970, 16423, 17325])
        self.assertNotIn(18000, proc["pids"])
        self.assertNotIn(500, proc["pids"])
        self.assertNotIn(1, proc["pids"])
        roles_by_pid = {p["pid"]: p["role"] for p in proc["processes"]}
        self.assertEqual(roles_by_pid[12929], "wrapper")
        self.assertEqual(roles_by_pid[17325], "child")

        # Fallback UID resolution via dumpsys package + symbolic USER column matches re-parented guest.
        ps_user_only = """PID USER NAME
1 0 init
17325 u0_a406 guest_game.exe
18000 u0_a407 other_app.exe
"""
        pkg_dump = "Package [com.example.launcher] (abc123):\n    userId=10406\n    appId=10406\n"
        self.assertEqual(parse_package_uid(pkg_dump), 10406)
        proc_fb = parse_ps_processes(ps_user_only, "com.example.launcher", target_uid=parse_package_uid(pkg_dump))
        self.assertEqual(proc_fb["pids"], [17325])
        self.assertEqual(proc_fb["child_pids"], [17325])
        self.assertEqual(proc_fb["wrapper_pids"], [])

        # Wrapper threads idle, re-parented same-UID child guest thread spinning -> hot_threads (NOT all_threads_idle).
        threads_1 = """PID TID S TIME NAME
12929 12929 S 00:00:10 main
12929 12986 S 00:00:06 RenderThread
16423 16423 S 00:00:00 start.exe
17325 17325 S 00:00:01 guest_game.exe
17325 17574 R 00:00:40 WorkerHot
"""
        threads_2 = """PID TID S TIME NAME
12929 12929 S 00:00:10 main
12929 12986 S 00:00:06 RenderThread
16423 16423 S 00:00:00 start.exe
17325 17325 S 00:00:01 guest_game.exe
17325 17574 R 00:00:41 WorkerHot
"""
        adb = ScriptedAdb(
            layers=[LAYER_A],
            latency_by_layer={LAYER_A: _make_latency_text(16_666_666, [1_000_000_000])},
            ps_out=ps_uid_table,
            ps_threads_seq=[threads_1, threads_2],
        )
        with tempfile.TemporaryDirectory() as tmp:
            res = capture_incident_bundle(
                adb,
                out_dir=Path(tmp),
                episode_id="ep-0001-20261221T020834Z",
                stage="initial",
                threshold_s=15.0,
                no_present_s=15.0,
                measurement_epoch=1,
                package="com.example.launcher",
                surface_layer=LAYER_A,
                layer_status="active",
                layer_candidates=[LAYER_A],
                manual_override=False,
                preceding_timeline=[],
                no_screenshot=True,
                thread_delta_window_s=1.0,
                sleep_fn=lambda _: None,
            )
            bundle = res["bundle"]
            self.assertEqual(bundle["heuristic_hint"], "hot_threads")
            self.assertTrue(any("child thread" in line and "guest_game.exe" in line for line in bundle["heuristic_basis"]))
            pm = bundle["process_memory"]
            self.assertEqual(pm["app_uid"], 10406)
            self.assertEqual(pm["wrapper_pids"], [12929])
            self.assertEqual(pm["child_pids"], [12970, 16423, 17325])

            tcd = bundle["thread_cpu_delta"]
            self.assertEqual(tcd["status"], "available")
            self.assertEqual(tcd["wrapper_threads"]["thread_count"], 2)
            self.assertEqual(tcd["wrapper_threads"]["total_delta_ticks"], 0)
            self.assertEqual(tcd["wrapper_threads"]["hot_threads"], [])
            self.assertEqual(tcd["child_threads"]["thread_count"], 3)
            self.assertEqual(tcd["child_threads"]["total_delta_ticks"], 100)
            self.assertEqual(len(tcd["child_threads"]["hot_threads"]), 1)
            hot_t = tcd["child_threads"]["hot_threads"][0]
            self.assertEqual(hot_t["pid"], 17325)
            self.assertEqual(hot_t["tid"], 17574)
            self.assertEqual(hot_t["process_role"], "child")
            self.assertEqual(hot_t["process_name"], "guest_game.exe")

            # Verify dumpsys package fallback path is used when wrapper is absent from ps.
            adb_fb = ScriptedAdb(
                layers=[LAYER_A],
                latency_by_layer={LAYER_A: _make_latency_text(16_666_666, [1_000_000_000])},
                ps_out=ps_user_only,
                ps_threads_seq=[
                    "PID TID S TIME NAME\n17325 17574 R 00:00:10 WorkerHot\n",
                    "PID TID S TIME NAME\n17325 17574 R 00:00:11 WorkerHot\n",
                ],
                dumpsys_package_out=pkg_dump,
            )
            res_fb = capture_incident_bundle(
                adb_fb,
                out_dir=Path(tmp),
                episode_id="ep-0002-20261221T020834Z",
                stage="initial",
                threshold_s=15.0,
                no_present_s=15.0,
                measurement_epoch=1,
                package="com.example.launcher",
                surface_layer=LAYER_A,
                layer_status="active",
                layer_candidates=[LAYER_A],
                manual_override=False,
                preceding_timeline=[],
                no_screenshot=True,
                thread_delta_window_s=1.0,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(res_fb["bundle"]["heuristic_hint"], "hot_threads")
            self.assertEqual(res_fb["bundle"]["process_memory"]["pids"], [17325])
            self.assertEqual(res_fb["bundle"]["process_memory"]["app_uid"], 10406)


class IncidentBundleAndRedactionTests(unittest.TestCase):
    def test_incident_bundle_contents_bounds_async_and_redaction(self):
        leaky_log = (
            f"12-20 18:00:00.000  1000  1010 W Vulkan: device {FAKE_SERIAL} tcp {FAKE_TCP}\n"
            f"12-20 18:00:00.100  1000  1010 I Adreno: tls {FAKE_TLS} wait\n"
        )
        adb = ScriptedAdb(
            latency_by_layer={LAYER_A: _make_latency_text(16_666_666, [1_000_000_000])},
            ps_threads_seq=[PS_THREADS_HOT_1, PS_THREADS_HOT_2],
            logcat_out=leaky_log,
            crash_out=f"crash on {FAKE_SERIAL} {FAKE_TCP}\n",
        )
        with tempfile.TemporaryDirectory() as tmp:
            res = capture_incident_bundle(
                adb,
                out_dir=Path(tmp),
                episode_id="ep-0001-20261220T232000Z",
                stage="initial",
                threshold_s=15.0,
                no_present_s=15.0,
                measurement_epoch=1,
                package="com.example.demo",
                surface_layer=LAYER_A,
                layer_status="active",
                layer_candidates=[LAYER_A],
                manual_override=False,
                preceding_timeline=[{"schema": TIMELINE_SCHEMA, "note": f"adb -s {FAKE_SERIAL} {FAKE_TCP}"}],
                no_screenshot=False,
                cmd_timeout_s=3.5,
                screenshot_timeout_s=6.0,
                thread_delta_window_s=0.0,
                sleep_fn=lambda _: None,
            )
            bundle_path = Path(res["bundle_path"])
            self.assertEqual(bundle_path.name, "bundle-15s.json")
            self.assertTrue(bundle_path.is_file())
            raw_text = bundle_path.read_text(encoding="utf-8")
            self.assertNotIn(FAKE_SERIAL, raw_text)
            self.assertNotIn(FAKE_TCP, raw_text)
            self.assertNotIn(FAKE_TLS, raw_text)

            data = json.loads(raw_text)
            self.assertEqual(data["schema"], INCIDENT_SCHEMA)
            self.assertEqual(data["incident_type"], "no_present")
            self.assertEqual(data["heuristic_hint"], "hot_threads")
            self.assertEqual(data["raw_latency"]["status"], "available")
            self.assertEqual(data["thread_cpu_delta"]["status"], "available")
            self.assertEqual(data["process_memory"]["status"], "available")
            self.assertEqual(data["thermals"]["status"], "available")
            self.assertEqual(data["logcat"]["tail"]["status"], "available")
            self.assertEqual(data["logcat"]["crash"]["status"], "available")
            self.assertGreaterEqual(len(data["logcat"]["driver_lines"]["lines"]), 2)
            self.assertEqual(data["screenshot"]["status"], "available")
            self.assertTrue(Path(data["screenshot"]["path"]).is_file())
            self.assertEqual(Path(data["screenshot"]["path"]).name, "screen.png")

            # Verify bounded timeouts were forwarded to ADB commands.
            shell_timeouts = [t for args, t in adb.calls if args[0] != "exec-out"]
            self.assertTrue(all(t == 3.5 for t in shell_timeouts))

    def test_incident_bundle_no_screenshot_and_unreadable_threads_graceful_fallback(self):
        adb = ScriptedAdb(
            latency_by_layer={LAYER_A: _make_latency_text(16_666_666, [1_000_000_000])},
            threads_unreadable=True,
            meminfo_out=MEMINFO_HEALTHY,
        )
        with tempfile.TemporaryDirectory() as tmp:
            res = capture_incident_bundle(
                adb,
                out_dir=Path(tmp),
                episode_id="ep-0001-20261220T232000Z",
                stage="followup",
                threshold_s=60.0,
                no_present_s=60.0,
                measurement_epoch=1,
                package="com.example.demo",
                surface_layer=LAYER_A,
                layer_status="active",
                layer_candidates=[LAYER_A],
                manual_override=False,
                preceding_timeline=[],
                no_screenshot=True,
                thread_delta_window_s=0.0,
            )
            bundle = res["bundle"]
            self.assertEqual(Path(res["bundle_path"]).name, "bundle-60s.json")
            self.assertEqual(bundle["screenshot"]["status"], "disabled")
            self.assertEqual(bundle["thread_cpu_delta"]["status"], "unavailable")
            self.assertEqual(bundle["process_memory"]["status"], "available")
            self.assertEqual(bundle["heuristic_hint"], "indeterminate")

    def test_async_incident_manager_returns_immediately(self):
        started = threading.Event()
        release = threading.Event()
        adb = ScriptedAdb(latency_by_layer={LAYER_A: _make_latency_text(16_666_666, [1_000_000_000])})

        def _slow_sleep(_secs: float) -> None:
            started.set()
            release.wait(timeout=5.0)

        with tempfile.TemporaryDirectory() as tmp:
            mgr = IncidentCaptureManager(
                adb,
                out_dir=Path(tmp),
                no_screenshot=True,
                thread_delta_window_s=0.01,
                sleep_fn=_slow_sleep,
            )
            t0 = time.monotonic()
            target = mgr.submit(
                episode_id="ep-0001-20261220T232000Z",
                stage="initial",
                threshold_s=15.0,
                no_present_s=15.0,
                measurement_epoch=1,
                package="com.example.demo",
                surface_layer=LAYER_A,
                layer_status="active",
                layer_candidates=[LAYER_A],
                manual_override=False,
                preceding_timeline=[],
            )
            submit_ms = (time.monotonic() - t0) * 1000.0
            self.assertLess(submit_ms, 200.0)
            self.assertTrue(started.wait(timeout=2.0))
            release.set()
            done = mgr.close(wait=True, timeout=5.0)
            self.assertEqual(len(done), 1)
            self.assertTrue(target.is_file())


class FaultMarkerTests(unittest.TestCase):
    TABLE = {
        "version": "0.1.0",
        "domain": "synthcore",
        "signatures": [
            {"id": "synth_ring_hang", "source": "logcat", "pattern": "SynthCore: ring \\d+ stopped"},
            {"id": "synth_restart", "source": "dropbox", "pattern": "SubsystemRestart"},
        ],
    }

    def _scanner(self) -> FaultMarkerScanner:
        return FaultMarkerScanner(load_signature_tables([self.TABLE]), session_start_mono_ns=100_000_000_000)

    def test_scanner_uses_log_time_coalesces_bursts_and_reports_gaps(self):
        sc = self._scanner()
        hang = "  1000  1001 E SynthCore: ring 3 stopped"
        poll = f"99.000{hang}\n100.000  1  1 I App: start\n103.250{hang}\n103.300{hang} again\n109.000{hang}\n"
        markers = sc.ingest(poll)
        self.assertEqual([(m["monotonic_s"], m["count"]) for m in markers], [(3.25, 2), (9.0, 1)])
        self.assertEqual(sc.ingest(poll), [])  # same tail re-read
        self.assertEqual(sc.gaps, 0)
        sc.ingest("150.000  1  1 I App: later\n")
        self.assertEqual(sc.gaps, 1)

    def test_scanner_needs_logcat_rules_and_a_session_clock(self):
        dropbox_only = {**self.TABLE, "signatures": self.TABLE["signatures"][1:]}
        with self.assertRaises(TelemetryError):
            FaultMarkerScanner(load_signature_tables([dropbox_only]), session_start_mono_ns=1)
        blind = FaultMarkerScanner(load_signature_tables([self.TABLE]), session_start_mono_ns=None)
        self.assertEqual(blind.scan(ScriptedAdb(), timeout_s=1.0)["fault_scan"]["reason"], "no_session_clock")

    def test_run_telemetry_writes_markers_and_nested_counters_to_timeline(self):
        row = {
            "v": 1, "seq": 1, "pid": 1000, "counter_epoch": "e1", "reporter_scope": "process", "device_id": None,
            "mono_ns": 101_000_000_000, "compile_count": 0, "compile_ns": 0, "fence_wait_count": 0, "fence_wait_ns": 0,
            "submit_count": 1, "present_count": 1, "alloc_requested_bytes": 0,
            "synth_wait_buckets": {f"bucket_{i:02d}": i for i in range(70)},
        }
        payload = json.dumps(row, separators=(",", ":"))
        self.assertGreater(len(payload), 1024)
        adb = ScriptedAdb(layers=[LAYER_A], latency_by_layer={LAYER_A: _make_latency_text(16_666_666, [1_000_000_000])})

        def hook(args, _timeout):
            if args[0] == "logcat" and "-s" in args:
                return f"101.000  1000  1001 I FreePVRStats: {payload}\n102.000  1000  1001 I FreePVRStats: {{cut\n"
            if args[:3] == ("logcat", "-b", "crash,kernel,main,system"):
                return "100.000  1  1 I App: start\n100.500  1000  1001 E SynthCore: ring 3 stopped\n"
            return None

        adb.on_shell_hook = hook
        clock = FakeClock()
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_telemetry(
                adb, out_dir=tmp, package="com.example.demo", duration_s=2.0, no_screenshot=True,
                enable_driver_stats=True, signatures=[self.TABLE], session_start_mono_ns=100_000_000_000,
                time_fn=clock.monotonic, wall_time_fn=clock.time, sleep_fn=clock.sleep,
            )
            rows = [json.loads(ln) for ln in Path(tmp, "timeline.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertGreater(len(rows), 1)
        markers = [m for r in rows for m in r["fault_markers"]]
        self.assertEqual([(m["id"], m["monotonic_s"]) for m in markers], [("synth_ring_hang", 0.5)])
        self.assertEqual(rows[0]["driver_stats"]["streams"][0]["nested_counters"], {"synth_wait_buckets": row["synth_wait_buckets"]})
        self.assertEqual((summary["fault_markers"], summary["driver_stats_rejected_rows"]), (1, 1))
        human = _format_telemetry_human(rows[0])
        self.assertIn("drv_rejected=1", human)
        self.assertIn("FAULT=synth_ring_hang@0.5s", human)


class EndToEndReplayAndCliTests(unittest.TestCase):
    def test_replay_stall_15s_and_followup_60s_and_never_kills_app(self):
        step = 16_666_666
        base = 5_000_000_000
        # First 3 polls present frames; all subsequent polls return the same last timestamp (stalled).
        lat_seq = [
            _make_latency_text(step, [base + i * step for i in range(10)]),
            _make_latency_text(step, [base + i * step for i in range(15)]),
            _make_latency_text(step, [base + i * step for i in range(20)]),
        ]
        adb = ScriptedAdb(
            layers=[LAYER_A],
            latency_by_layer={LAYER_A: lat_seq},
            ps_threads_seq=[PS_THREADS_IDLE_1, PS_THREADS_IDLE_2],
        )
        clock = FakeClock()

        with tempfile.TemporaryDirectory() as tmp:
            summary = run_telemetry(
                adb,
                out_dir=Path(tmp),
                package="com.example.demo",
                duration_s=65.0,
                interval_s=1.0,
                stall_sec=15.0,
                stall_followup_sec=60.0,
                no_screenshot=False,
                thread_delta_window_s=0.0,
                time_fn=clock.monotonic,
                wall_time_fn=clock.time,
                sleep_fn=clock.sleep,
                incident_sleep_fn=lambda _: None,
            )
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["incidents_triggered"], 2)
            self.assertEqual(len(summary["incident_bundles"]), 2)
            self.assertEqual(summary["incident_errors"], [])

            timeline_lines = (Path(tmp) / "timeline.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertGreaterEqual(len(timeline_lines), 65)
            rows = [json.loads(ln) for ln in timeline_lines]
            self.assertTrue(all(r["schema"] == TIMELINE_SCHEMA for r in rows))

            bundle_names = sorted(Path(p).name for p in summary["incident_bundles"])
            self.assertEqual(bundle_names, ["bundle-15s.json", "bundle-60s.json"])

            # Verify watchdog never issued force-stop or kill commands.
            for args, _ in adb.calls:
                joined = " ".join(args)
                self.assertNotIn("force-stop", joined)
                self.assertNotIn("kill", joined)

    def test_failed_adb_emits_null_never_zero_presents(self):
        adb = ScriptedAdb(fail_all=True)
        clock = FakeClock()
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_telemetry(
                adb,
                out_dir=Path(tmp),
                package="com.example.demo",
                duration_s=1.0,
                interval_s=1.0,
                no_screenshot=True,
                time_fn=clock.monotonic,
                wall_time_fn=clock.time,
                sleep_fn=clock.sleep,
            )
            self.assertTrue(summary["ok"])
            rows = [
                json.loads(ln)
                for ln in (Path(tmp) / "timeline.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertGreaterEqual(len(rows), 1)
            for row in rows:
                self.assertEqual(row["query_status"], "unavailable")
                self.assertEqual(row["presentation"]["status"], "unavailable")
                self.assertIsNone(row["presentation"]["new_presents"])
                self.assertIsNone(row["presentation"]["present_fps"])
                self.assertIsNone(row["presentation"]["ring_truncated"])
                self.assertEqual(row["process"]["threads_status"], "unavailable")
                self.assertTrue(row["watchdog"]["paused"])
                self.assertNotIn(FAKE_SERIAL, json.dumps(row))
                self.assertNotIn(FAKE_TCP, json.dumps(row))

    def test_cli_parser_and_subcommand_json_run(self):
        parser = build_parser()
        args = parser.parse_args(
            [
                "telemetry",
                "--package",
                "com.example.demo",
                "--surface-layer",
                LAYER_A,
                "--out",
                "/tmp/tel-out",
                "--duration",
                "2",
                "--interval",
                "1.0",
                "--stall-sec",
                "15",
                "--stall-followup-sec",
                "60",
                "--no-screenshot",
                "--json",
            ]
        )
        self.assertEqual(args.command, "telemetry")
        self.assertEqual(args.package, "com.example.demo")
        self.assertEqual(args.surface_layer, LAYER_A)
        self.assertEqual(args.duration, 2.0)
        self.assertEqual(args.interval, 1.0)
        self.assertEqual(args.stall_sec, 15.0)
        self.assertEqual(args.stall_followup_sec, 60.0)
        self.assertTrue(args.no_screenshot)
        self.assertTrue(args.json)

        adb = ScriptedAdb(
            layers=[LAYER_A],
            latency_by_layer={LAYER_A: _make_latency_text(16_666_666, [1_000_000_000, 1_016_666_666])},
        )
        with tempfile.TemporaryDirectory() as tmp:
            stdout = io.StringIO()
            with mock.patch("phonelab.__main__._resolve_adb", return_value=adb), \
                 contextlib.redirect_stdout(stdout):
                rc = cli_main(
                    [
                        "telemetry",
                        "--package",
                        "com.example.demo",
                        "--out",
                        tmp,
                        "--duration",
                        "0",
                        "--no-screenshot",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(stdout.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["schema"], TIMELINE_SCHEMA)
            self.assertEqual(payload["records_emitted"], 1)
            self.assertTrue((Path(tmp) / "timeline.jsonl").is_file())
            self.assertNotIn(FAKE_SERIAL, stdout.getvalue())

            # Invalid package returns exit code 2.
            err_out = io.StringIO()
            with mock.patch("phonelab.__main__._resolve_adb", return_value=adb), \
                 contextlib.redirect_stdout(err_out):
                rc_bad = cli_main(
                    ["telemetry", "--package", "com.example.demo;id", "--out", tmp, "--duration", "0", "--json"]
                )
            self.assertEqual(rc_bad, 2)
            self.assertFalse(json.loads(err_out.getvalue())["ok"])

            # Invalid interval returns exit code 2.
            err_int = io.StringIO()
            with mock.patch("phonelab.__main__._resolve_adb", return_value=adb), \
                 contextlib.redirect_stdout(err_int):
                rc_int = cli_main(
                    ["telemetry", "--package", "com.example.demo", "--out", tmp, "--interval", "0", "--json"]
                )
            self.assertEqual(rc_int, 2)
            self.assertFalse(json.loads(err_int.getvalue())["ok"])

    def test_replay_120hz_cadence_and_unreadable_threads_fallback(self):
        step_120 = 8_333_333  # ~120 Hz
        base = 20_000_000_000
        # 120 Hz stream across ~2s -> acquisition polls faster than 1 Hz (~0.37s) without ring wrap.
        poll_frames = [
            _make_latency_text(step_120, [base + i * step_120 for i in range(k * 40, k * 40 + 60)])
            for k in range(12)
        ]
        adb = ScriptedAdb(
            layers=[LAYER_A],
            latency_by_layer={LAYER_A: poll_frames},
            threads_unreadable=True,
        )
        clock = FakeClock()
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_telemetry(
                adb,
                out_dir=Path(tmp),
                package="com.example.demo",
                duration_s=2.0,
                interval_s=1.0,
                no_screenshot=True,
                time_fn=clock.monotonic,
                wall_time_fn=clock.time,
                sleep_fn=clock.sleep,
            )
            self.assertTrue(summary["ok"])
            rows = [
                json.loads(ln)
                for ln in (Path(tmp) / "timeline.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertGreaterEqual(len(rows), 2)
            steady = rows[-1]
            pres = steady["presentation"]
            self.assertEqual(pres["status"], "available")
            self.assertAlmostEqual(pres["refresh_hz"], 120.0, delta=0.5)
            self.assertLess(pres["poll_interval_s"], 0.45)
            self.assertIsNotNone(pres["present_fps"])
            self.assertGreater(pres["present_fps"], 0.0)
            self.assertAlmostEqual(pres["frame_time_p50_ms"], 8.333, delta=0.05)
            self.assertAlmostEqual(pres["frame_time_p95_ms"], 8.333, delta=0.05)
            self.assertAlmostEqual(pres["frame_time_p99_ms"], 8.333, delta=0.05)
            self.assertAlmostEqual(pres["max_delta_ms"], 8.333, delta=0.05)
            self.assertFalse(pres["ring_truncated"])

            # Graceful fallback when ps -T is unreadable: aggregate process data remains available.
            proc = steady["process"]
            self.assertEqual(proc["status"], "available")
            self.assertEqual(proc["pids"], [1000, 1001, 1002])
            self.assertEqual(proc["rss_kb"], 512000 + 64000 + 128000)
            self.assertEqual(proc["threads_status"], "unavailable")
            self.assertIsNone(proc["thread_count"])
            self.assertIsNone(proc["threads"])

    def test_replay_background_and_screen_off_suppress_false_stall_incidents(self):
        step = 16_666_666
        base = 30_000_000_000
        adb = ScriptedAdb(
            layers=[LAYER_A],
            latency_by_layer={LAYER_A: _make_latency_text(step, [base, base + step])},
        )
        clock = FakeClock()

        def _hook(args: tuple[str, ...], _timeout: float):
            t = clock.monotonic()
            # t in [0, 5): foreground & screen on (armed at t=0, stalls 5s)
            # t in [5, 25): app backgrounded (timer MUST pause)
            # t in [25, 45): screen off (timer MUST pause)
            if args[:3] == ("dumpsys", "activity", "activities"):
                return DUMPSYS_ACTIVITY_OTHER if 5.0 <= t < 25.0 else DUMPSYS_ACTIVITY_DEMO
            if args[:2] == ("dumpsys", "power"):
                return DUMPSYS_POWER_OFF if 25.0 <= t < 45.0 else DUMPSYS_POWER_ON
            return None

        adb.on_shell_hook = _hook
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_telemetry(
                adb,
                out_dir=Path(tmp),
                package="com.example.demo",
                duration_s=45.0,
                interval_s=1.0,
                stall_sec=15.0,
                stall_followup_sec=60.0,
                no_screenshot=True,
                time_fn=clock.monotonic,
                wall_time_fn=clock.time,
                sleep_fn=clock.sleep,
            )
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["incidents_triggered"], 0)
            rows = [
                json.loads(ln)
                for ln in (Path(tmp) / "timeline.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            # Verify no_present_s never reached 15.0 despite 45s wall elapsed.
            max_no_present = max(
                (r["watchdog"]["no_present_s"] for r in rows if r["watchdog"]["no_present_s"] is not None),
                default=0.0,
            )
            self.assertLess(max_no_present, 10.0)


if __name__ == "__main__":
    unittest.main()
