"""Thermal-guarded workflows: exact boundaries, fail-closed sampling, bounded aborts, and role limits.

Workflow runs drive real local processes through a fake adb; no device is contacted.
"""
from __future__ import annotations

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

from phonelab import exec_cmd, journal, lock, vitals
from phonelab.__main__ import build_parser
from phonelab.adb import Adb
from phonelab.handoff import OWNER_HANDOFF_EXIT_CODE, WAIT_UNLOCK, OwnerHandoff
from phonelab.journal import list_unresolved_journals
from phonelab.lock import LockError, acquire_lock, lock_status, release_lock
from phonelab.registry import build_describe_payload
from phonelab.telemetry import run_telemetry
from phonelab.vitals import (
    THERMAL_WORKFLOW_SCHEMA,
    WORKFLOW_OPERATIONS,
    ThermalGuard,
    ThermalWorkflowSpec,
    WorkflowOperation,
    run_thermal_workflow,
)

SERIAL = "SYNTH_TEST_THERMAL_01"
KEY = "synth-thermal"
OWNER = "thermal-agent"
# Host processes start slowly on a loaded CI machine; this bounds "promptly" without flaking.
LATENCY_LIMIT_MS = 4000.0

FAKE_ADB = """\
#!/bin/sh
state=$FAKE_DEVICE_STATE
[ "$1" = "-s" ] || exit 64
shift 2
printf '%s\\n' "$*" >> "$state/calls"
[ "$1" = shell ] || exit 64
shift
case "$*" in
  *phonelab-exec-*|"for n in "*) PATH="{bin}:$PATH" exec /bin/sh -c "$*" ;;
  "dumpsys thermalservice")
    [ -f "$state/sensor_hangs" ] && exec sleep 30
    echo "Current temperatures from HAL:"
    [ -f "$state/temp" ] && echo "  Temperature{{mValue=$(cat "$state/temp"), mType=0, mName=CPU, mStatus=0}}"
    exit 0 ;;
  "dumpsys window policy")
    echo "    KeyguardServiceDelegate"; echo "      showing=$(cat "$state/locked" 2>/dev/null || echo false)" ;;
  "settings get system screen_off_timeout") cat "$state/screen_off_timeout" ;;
  "cat /proc/sys/kernel/random/boot_id") echo boot-1 ;;
  *) exit 0 ;;
esac
"""

FAKE_PS = """\
#!{python} -ES
import os, subprocess, sys
assert sys.argv[1] == "-s" and sys.argv[3:] == ["-o", "pgid="], sys.argv
wanted = [int(sid) for sid in sys.argv[2].split(",")]
for pid in subprocess.run(["/bin/ps", "-A", "-o", "pid="], capture_output=True, text=True).stdout.split():
    try:
        if os.getsid(int(pid)) in wanted:
            print(f"{{os.getpgid(int(pid)):5}}")
    except OSError:
        pass
"""

FAKE_TIMEOUT = """\
#!{python} -ES
import os, signal, subprocess, sys
args = sys.argv[1:]
while args[0].startswith("-"):
    args = args[2:]
child = subprocess.Popen(args[1:], preexec_fn=lambda: os.setpgid(0, 0))
try:
    child.wait(float(args[0]))
except subprocess.TimeoutExpired:
    os.killpg(child.pid, signal.SIGKILL)
    child.wait()
    sys.exit(124)
sys.exit(child.returncode)
"""

SCREEN_TIMEOUT = {"category": "settings", "target": "system/screen_off_timeout"}
KEYGUARD = {"category": "screen_lock_observation", "target": "keyguard"}
SAMPLE = {"op": "vitals.sample", "deadline_s": 30}

_TOOLS: Path


def _script(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def setUpModule():
    """Create the fake tools once and warm them up: macOS scans a new executable on its first run."""
    global _TOOLS
    tmp = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(tmp.cleanup)
    _TOOLS = Path(tmp.name).resolve()
    _script(_TOOLS / "adb", FAKE_ADB.format(bin=_TOOLS))
    _script(_TOOLS / "ps", FAKE_PS.format(python=sys.executable))
    _script(_TOOLS / "timeout", FAKE_TIMEOUT.format(python=sys.executable))
    env = {**os.environ, "FAKE_DEVICE_STATE": str(_TOOLS)}
    for argv in (["adb", "-s", SERIAL, "shell", "true"], ["ps", "-s", str(os.getsid(0)), "-o", "pgid="], ["timeout", "-k", "1", "5", "true"]):
        subprocess.run([str(_TOOLS / argv[0]), *argv[1:]], env=env, check=True)


def spec_dict(**changes) -> dict:
    return {
        "schema": THERMAL_WORKFLOW_SCHEMA,
        "sensor": "max_soc_c",
        "start_below_c": 39.0,
        "abort_at_or_above_c": 41.0,
        "sample_interval_ms": 50,
        "max_sample_age_ms": 5000,
        "cooldown_timeout_s": 0,
        "pre_checks": [],
        "post_checks": [SCREEN_TIMEOUT],
        "stages": [SAMPLE],
        **changes,
    }


def parse(**changes) -> ThermalWorkflowSpec:
    return ThermalWorkflowSpec.from_spec(spec_dict(**changes))


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class GuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.guard = ThermalGuard(parse(sample_interval_ms=100, max_sample_age_ms=500), time_fn=self.clock)

    def feed(self, temp_c: float | None, after_s: float = 0.1) -> None:
        self.clock.now += after_s
        self.guard.record(temp_c, started_at=self.clock.now)

    def test_start_boundary_is_strictly_below(self) -> None:
        self.assertFalse(self.guard.try_start(), "no sample yet")
        self.feed(39.00)
        self.assertFalse(self.guard.try_start())
        self.feed(38.99)
        self.assertTrue(self.guard.try_start())
        self.assertEqual(self.guard.summary()["start_temp_c"], 38.99)

    def test_abort_boundary_is_inclusive(self) -> None:
        self.feed(38.99)
        self.guard.try_start()
        self.feed(40.99)
        self.assertIsNone(self.guard.breach())
        self.feed(41.00)
        breach = self.guard.breach()
        self.assertEqual((breach.reason, breach.temp_c), ("threshold", 41.00))

    def test_hot_samples_only_wait_before_the_start(self) -> None:
        self.feed(55.0)
        self.assertIsNone(self.guard.breach())
        self.assertFalse(self.guard.try_start())

    def test_a_spike_between_polls_stays_latched(self) -> None:
        self.feed(38.0)
        self.guard.try_start()
        self.feed(41.5)
        self.feed(30.0)
        self.assertEqual(self.guard.breach().temp_c, 41.5)
        self.assertFalse(self.guard.try_start())

    def test_sample_age_boundary_and_gap(self) -> None:
        self.feed(38.0)
        self.guard.try_start()
        last = self.clock.now
        self.clock.now = last + 0.5
        self.assertIsNone(self.guard.breach(), "exactly max_sample_age_ms is still fresh")
        self.clock.now = last + 0.501
        breach = self.guard.breach()
        self.assertEqual(breach.reason, "stale_sample")
        self.assertAlmostEqual(breach.since, last + 0.5)
        self.assertGreater(breach.sample_age_ms, 500)
        summary = self.guard.summary()
        self.assertEqual(summary["gap_count"], 1)
        self.assertAlmostEqual(summary["gaps"][0]["duration_ms"], 501, places=1)

    def test_a_late_sample_does_not_erase_a_stale_gap(self) -> None:
        self.feed(38.0)
        self.guard.try_start()
        self.feed(38.0, after_s=0.7)
        self.assertEqual(self.guard.breach().reason, "stale_sample")

    def test_age_counts_from_the_start_of_the_read(self) -> None:
        self.feed(38.0)
        begun = self.clock.now
        self.clock.now += 0.4
        self.guard.record(38.0, started_at=begun)
        self.clock.now += 0.2
        self.assertEqual(self.guard.breach().reason, "stale_sample")

    def test_one_missing_sample_trips_and_is_a_gap(self) -> None:
        self.feed(38.0)
        self.guard.try_start()
        self.feed(None)
        self.assertEqual(self.guard.breach().reason, "missing_sample")
        self.assertEqual(self.guard.summary()["gap_count"], 1)

    def test_missed_samples_are_counted_and_the_list_is_bounded(self) -> None:
        for _ in range(40):
            self.feed(38.0, after_s=0.3)
        summary = self.guard.summary()
        self.assertIsNone(self.guard.breach())
        self.assertEqual(summary["gap_count"], 40)
        self.assertEqual(len(summary["gaps"]), 32)
        self.assertAlmostEqual(summary["max_gap_ms"], 300, places=1)


class SpecTests(unittest.TestCase):
    def test_every_field_is_required_so_no_threshold_is_built_in(self) -> None:
        for name in spec_dict():
            raw = spec_dict()
            del raw[name]
            with self.subTest(field=name), self.assertRaisesRegex(ValueError, name):
                ThermalWorkflowSpec.from_spec(raw)
        for field in ThermalWorkflowSpec.__dataclass_fields__.values():
            self.assertIs(field.default, field.default_factory, f"{field.name} has a default")

    def test_bad_limits_are_refused(self) -> None:
        bad = {
            "schema": ["phonelab.thermal-workflow.v2"],
            "sensor": ["cpu; reboot", None, ["max_soc_c"]],
            "start_below_c": [41.0, 42.0, "39", True, float("nan"), None],
            "abort_at_or_above_c": [39.0, float("inf"), "41"],
            "sample_interval_ms": [0, -1, 1.5, True],
            "max_sample_age_ms": [50, 49, float("nan")],
            "cooldown_timeout_s": [-1, float("inf"), None],
            "stages": [[], [SAMPLE] * 33, SAMPLE, "vitals.sample"],
            "pre_checks": [None, KEYGUARD, [KEYGUARD, KEYGUARD]],
            "post_checks": [[{"category": "settings", "target": "secure/android_id"}]],
        }
        for name, values in bad.items():
            for value in values:
                with self.subTest(field=name, value=value), self.assertRaises(ValueError):
                    parse(**{name: value})

    def test_stages_are_flat_registered_ids_only(self) -> None:
        marker = "reboot-marker"
        bad = {
            "unknown id": {"op": marker, "deadline_s": 5},
            "shell fragment": {"op": f"vitals.sample; {marker}", "deadline_s": 5},
            "command list": {"op": ["sh", "-c", marker], "deadline_s": 5},
            "argv field": {**SAMPLE, "argv": [marker]},
            "shell field": {**SAMPLE, "shell": marker},
            "condition": {**SAMPLE, "if": marker},
            "when": {**SAMPLE, "when": marker},
            "loop": {**SAMPLE, "loop": 3},
            "repeat": {**SAMPLE, "repeat": 3},
            "nested stages": {**SAMPLE, "stages": [SAMPLE]},
            "bare list": [SAMPLE],
            "no deadline": {"op": "vitals.sample"},
            "zero deadline": {"op": "vitals.sample", "deadline_s": 0},
            "deadline above cap": {"op": "vitals.sample", "deadline_s": 121},
            "endless": {"op": "vitals.sample", "deadline_s": float("inf")},
            "timed without duration": {"op": "exec.cpu-load", "deadline_s": 5},
            "duration past deadline": {"op": "exec.cpu-load", "deadline_s": 5, "duration_s": 5},
            "duration on untimed": {**SAMPLE, "duration_s": 1},
        }
        for name, stage in bad.items():
            with self.subTest(name), self.assertRaises(ValueError) as caught:
                parse(stages=[stage])
            self.assertNotIn(marker, str(caught.exception))
        for name in ("loop", "if", "on_abort"):
            with self.subTest(top_level=name), self.assertRaises(ValueError):
                parse(**{name: 1})

    def test_registry_is_closed_and_adds_no_command(self) -> None:
        with self.assertRaises(TypeError):
            WORKFLOW_OPERATIONS["x"] = None  # type: ignore[index]
        self.assertEqual(
            {op: "personal" in entry.roles for op, entry in WORKFLOW_OPERATIONS.items()},
            {"vitals.sample": True, "faults.check-gpu": True, "telemetry.run": True, "exec.cpu-load": False},
        )
        self.assertEqual(build_describe_payload(build_parser())["command_count"], 48)


class WorkflowCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state, self.locks = self.root / "state", self.root / "locks"
        self.state.mkdir()
        self.adb = Adb(serial=SERIAL, adb=str(_TOOLS / "adb"))
        self.adb.lock_key = self.adb.tag = KEY
        self.adb.hardware_id = "a1b2c3d4"
        self.pool = self.root / "pool.json"
        self.write_pool("lab")
        env = {"PHONELAB_POOL_CONFIG": str(self.pool), "FAKE_DEVICE_STATE": str(self.state)}
        for patcher in (
            mock.patch.dict(os.environ, env),
            mock.patch.object(journal, "_GPU_HEALTH_INTERVAL_S", 0),
            mock.patch.object(vitals, "_CPU_LOAD_ARGV", ("sleep", "60")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in [n for n in os.environ if n.startswith("PHONELAB_LEASE_") or n == "ANDROID_SERIAL"]:
            del os.environ[name]
        self.put("temp", "38.99")
        self.put("screen_off_timeout", "60000")

    def write_pool(self, role: str) -> None:
        entry = {"alias": KEY, "mode": "adb", "codename": KEY, "role": role, "serial": SERIAL}
        self.pool.write_text(json.dumps({"host": "local", "devices": [entry]}), encoding="utf-8")

    def put(self, name: str, text: str = "") -> None:
        # Replace atomically: the fake device may be reading at the same moment.
        part = self.root / f"{name}.part"
        part.write_text(text, encoding="utf-8")
        part.replace(self.state / name)

    def calls(self) -> str:
        path = self.state / "calls"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def run_spec(self, **changes) -> dict:
        return run_thermal_workflow(
            self.adb, parse(**changes), owner=OWNER, lock_dir=self.locks, out_dir=self.root / "out"
        )

    def register(self, run, op: str = "test.op", roles=("lab", "personal"), max_deadline_s: float = 60.0) -> dict:
        """Add a test-only operation and return a stage that uses it."""
        operations = {**vitals.WORKFLOW_OPERATIONS, op: WorkflowOperation(run, frozenset(roles), max_deadline_s)}
        patcher = mock.patch.object(vitals, "WORKFLOW_OPERATIONS", operations)
        patcher.start()
        self.addCleanup(patcher.stop)
        return {"op": op, "deadline_s": max_deadline_s}

    def quiet_stage(self, on_start=lambda: None) -> dict:
        """A stage that blocks in one device command and emits nothing."""

        def _run(ctx):
            on_start()
            ctx.adb.shell("dumpsys", "quiet", timeout=60)
            ctx.cancel.wait(60)
            raise vitals._StageError("interrupted")

        return self.register(_run, "test.quiet")

    def locked(self) -> bool:
        return bool(lock_status(KEY, lock_dir=self.locks)["locked"])

    def assert_clean(self, result: dict) -> None:
        self.assertEqual(result["teardown"], "restored", result)
        self.assertTrue(result["lease_released"])
        self.assertFalse(self.locked())
        self.assertEqual(list_unresolved_journals(self.locks, KEY), [])


class RunTests(WorkflowCase):
    def test_completes_from_just_below_the_start_limit(self) -> None:
        result = self.run_spec(pre_checks=[KEYGUARD])
        self.assertEqual((result["verdict"], result["exit_code"], result["ok"]), ("completed", 0, True), result)
        self.assertEqual(result["sampling"]["start_temp_c"], 38.99)
        self.assertEqual(result["stages"][0]["output"]["max_soc_c"], 38.99)
        self.assertTrue(result["pre_checks"][0]["met"])
        self.assertEqual(result["post_checks"][0]["status"], "restored")
        self.assertIsNone(result["abort"])
        self.assertNotIn(SERIAL, json.dumps(result))
        self.assert_clean(result)

    def test_refuses_at_exactly_the_start_limit(self) -> None:
        self.put("temp", "39.00")
        result = self.run_spec()
        self.assertEqual((result["verdict"], result["exit_code"]), ("cooldown_timeout", 4))
        self.assertEqual([s["status"] for s in result["stages"]], ["skipped"])
        self.assert_clean(result)

    def test_waits_for_the_device_to_cool(self) -> None:
        self.put("temp", "39.00")
        timer = threading.Timer(0.5, self.put, ("temp", "38.99"))
        timer.start()
        self.addCleanup(timer.join)
        result = self.run_spec(cooldown_timeout_s=30)
        self.assertEqual(result["verdict"], "completed", result)
        self.assertGreater(result["cooldown_waited_ms"], 300)

    def test_continues_just_below_the_abort_limit(self) -> None:
        def _run(ctx):
            self.put("temp", "40.99")
            ctx.cancel.wait(1.0)
            return {}

        result = self.run_spec(stages=[self.register(_run), SAMPLE])
        self.assertEqual(result["verdict"], "completed", result)
        self.assertEqual(result["sampling"]["max_temp_c"], 40.99)

    def test_quiet_stage_is_interrupted_at_the_abort_limit_with_the_lease_held(self) -> None:
        held: list[bool] = []
        observe = journal._observe_state

        def _observe(*args, **kwargs):
            held.append(self.locked())
            return observe(*args, **kwargs)

        stage = self.quiet_stage(on_start=lambda: self.put("temp", "41.00"))
        with mock.patch.object(journal, "_observe_state", _observe):
            result = self.run_spec(stages=[stage, SAMPLE, SAMPLE])
        self.assertEqual((result["verdict"], result["exit_code"]), ("thermal_abort", 4), result)
        self.assertEqual((result["abort"]["reason"], result["abort"]["temp_c"]), ("threshold", 41.0))
        self.assertLess(result["abort"]["latency_ms"], LATENCY_LIMIT_MS)
        self.assertEqual([s["status"] for s in result["stages"]], ["aborted", "skipped", "skipped"])
        self.assertEqual(held, [True, True], "baseline and post-check must both run under the lease")
        self.assertEqual(result["post_checks"][0]["status"], "restored")
        self.assert_clean(result)

    def test_hung_sensor_aborts_as_stale_with_gap_and_latency(self) -> None:
        stage = self.quiet_stage(on_start=lambda: self.put("sensor_hangs"))
        result = self.run_spec(stages=[stage, SAMPLE], max_sample_age_ms=1500)
        self.assertEqual(result["verdict"], "thermal_abort", result)
        self.assertEqual(result["abort"]["reason"], "stale_sample")
        self.assertGreater(result["abort"]["sample_age_ms"], 1500)
        self.assertLess(result["abort"]["latency_ms"], LATENCY_LIMIT_MS)
        self.assertGreaterEqual(result["sampling"]["gaps"][-1]["duration_ms"], 1500)
        self.assertEqual(result["stages"][1]["status"], "skipped")
        self.assert_clean(result)

    def test_missing_sensor_aborts_before_and_during_stages(self) -> None:
        stage = self.quiet_stage(on_start=lambda: (self.state / "temp").unlink())
        during = self.run_spec(stages=[stage, SAMPLE])
        before = self.run_spec(cooldown_timeout_s=30)
        for result, statuses in ((during, ["aborted", "skipped"]), (before, ["skipped"])):
            self.assertEqual(result["verdict"], "thermal_abort", result)
            self.assertEqual(result["abort"]["reason"], "missing_sample")
            self.assertGreaterEqual(result["sampling"]["gap_count"], 1)
            self.assertEqual([s["status"] for s in result["stages"]], statuses)

    def test_cached_temperatures_do_not_count_as_samples(self) -> None:
        text = "Cached temperatures:\n  Temperature{mValue=30.0, mType=0, mName=CPU, mStatus=0}\n"
        adb = mock.Mock(shell=mock.Mock(return_value=text))
        self.assertIsNone(vitals.read_workflow_sensor(adb, "max_soc_c", timeout=1))
        adb.shell.return_value = text.replace("Cached temperatures", "Current temperatures from HAL")
        self.assertEqual(vitals.read_workflow_sensor(adb, "max_soc_c", timeout=1), 30.0)

    def test_stage_failure_and_deadline_skip_the_rest(self) -> None:
        def _fail(_ctx):
            raise RuntimeError(f"boom on {SERIAL}")

        failed = self.run_spec(stages=[self.register(_fail), SAMPLE])
        self.assertEqual((failed["verdict"], failed["exit_code"]), ("stage_failed", 1))
        self.assertEqual([s["status"] for s in failed["stages"]], ["failed", "skipped"])
        self.assertNotIn(SERIAL, json.dumps(failed))
        self.assert_clean(failed)

        slow = {**self.quiet_stage(), "deadline_s": 0.3}
        late = self.run_spec(stages=[slow, SAMPLE])
        self.assertEqual((late["verdict"], late["exit_code"]), ("stage_timeout", 1))
        self.assertEqual([s["status"] for s in late["stages"]], ["timed_out", "skipped"])
        self.assert_clean(late)

    def test_unproven_post_check_keeps_the_lease_and_the_abort_verdict(self) -> None:
        def _start():
            self.put("screen_off_timeout", "12345")
            self.put("temp", "41.00")

        result = self.run_spec(stages=[self.quiet_stage(on_start=_start)])
        self.assertEqual((result["verdict"], result["exit_code"]), ("thermal_abort", OWNER_HANDOFF_EXIT_CODE))
        self.assertEqual(result["teardown"], "wait_restore")
        self.assertEqual(result["post_checks"][0]["status"], "drifted")
        self.assertNotIn("12345", json.dumps(result))
        self.assertFalse(result["lease_released"])
        self.assertTrue(self.locked())
        retained = list_unresolved_journals(self.locks, KEY)
        self.assertEqual([j["workflow_verdict"] for j in retained], ["thermal_abort"])

    def test_a_stage_that_will_not_stop_keeps_the_lease(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)

        def _stuck(_ctx):
            self.put("temp", "41.00")
            release.wait(60)
            return {}

        stage = self.register(_stuck)
        with mock.patch.object(vitals, "_STAGE_STOP_LIMIT_S", 0.2):
            result = self.run_spec(stages=[stage, SAMPLE])
        self.assertEqual((result["verdict"], result["teardown"]), ("thermal_abort", "wait_restore"), result)
        self.assertEqual(result["stages"][1]["status"], "skipped")
        self.assertTrue(self.locked())

    def test_lost_lease_stops_work_and_leaves_the_journal(self) -> None:
        lost = LockError("lease is gone", reason="stale_generation")
        with mock.patch.object(vitals, "_WORKFLOW_LEASE_TTL_S", 3.0), mock.patch.object(
            lock, "renew_lock", side_effect=lost
        ):
            result = self.run_spec(stages=[self.quiet_stage(), SAMPLE])
        self.assertEqual((result["verdict"], result["exit_code"]), ("lease_lost", 4), result)
        self.assertEqual([s["status"] for s in result["stages"]], ["aborted", "skipped"])
        self.assertEqual((result["teardown"], result["lease_released"]), ("quarantined", False))
        self.assertEqual(len(list_unresolved_journals(self.locks, KEY)), 1)

    def test_refuses_a_device_that_is_already_leased(self) -> None:
        acquire_lock(KEY, owner=OWNER, ttl_s=600, lock_dir=self.locks)
        with self.assertRaises(LockError) as caught:
            self.run_spec()
        self.assertEqual(caught.exception.reason, "locked")
        self.assertTrue(self.locked(), "the caller's lease must survive")
        self.assertNotIn("thermalservice", self.calls())
        release_lock(KEY, owner=OWNER, lock_dir=self.locks)

    def test_failed_pre_check_gives_the_lease_back(self) -> None:
        self.put("locked", "true")
        with self.assertRaises(OwnerHandoff) as caught:
            self.run_spec(pre_checks=[KEYGUARD])
        self.assertEqual(caught.exception.code, WAIT_UNLOCK)
        self.assertFalse(self.locked())
        self.assertNotIn("thermalservice", self.calls())

    def test_sigterm_stops_the_stage_and_cleans_up(self) -> None:
        stage = self.quiet_stage(on_start=lambda: os.kill(os.getpid(), signal.SIGTERM))
        with self.assertRaises(KeyboardInterrupt):
            self.run_spec(stages=[stage])
        self.assertFalse(self.locked())
        self.assertEqual(list_unresolved_journals(self.locks, KEY), [])


class OperationTests(WorkflowCase):
    LOAD = {"op": "exec.cpu-load", "deadline_s": 60, "duration_s": 30}

    def test_cpu_load_completes_and_is_proven_gone(self) -> None:
        result = self.run_spec(stages=[{**self.LOAD, "duration_s": 0.5}])
        self.assertEqual(result["verdict"], "completed", result)
        self.assertGreaterEqual(result["stages"][0]["output"]["load_s"], 0.5)
        self.assert_clean(result)

    def test_cpu_load_is_killed_on_abort(self) -> None:
        timer = threading.Timer(1.5, self.put, ("temp", "41.00"))
        timer.start()
        self.addCleanup(timer.join)
        result = self.run_spec(stages=[self.LOAD, SAMPLE])
        self.assertEqual(result["verdict"], "thermal_abort", result)
        self.assertLess(result["abort"]["latency_ms"], LATENCY_LIMIT_MS)
        self.assertEqual([s["status"] for s in result["stages"]], ["aborted", "skipped"])
        self.assert_clean(result)

    def test_unproven_load_cleanup_keeps_the_lease(self) -> None:
        with mock.patch.object(exec_cmd, "_cleanup_remote", return_value="survivors"):
            result = self.run_spec(stages=[{**self.LOAD, "duration_s": 0.3}, SAMPLE])
        self.assertEqual((result["verdict"], result["exit_code"]), ("stage_failed", OWNER_HANDOFF_EXIT_CODE), result)
        self.assertTrue(self.locked())

    def test_telemetry_needs_an_output_directory_before_the_lease(self) -> None:
        spec = parse(stages=[{"op": "telemetry.run", "deadline_s": 60, "duration_s": 1}])
        with self.assertRaisesRegex(ValueError, "out_dir"):
            run_thermal_workflow(self.adb, spec, owner=OWNER, lock_dir=self.locks)
        self.assertEqual(self.calls(), "")

    def test_telemetry_cancel_ends_a_long_wait(self) -> None:
        cancel = threading.Event()
        timer = threading.Timer(0.3, cancel.set)
        timer.start()
        self.addCleanup(timer.join)
        adb = mock.Mock(shell=mock.Mock(return_value=""), redact=lambda text: text)
        began = time.monotonic()
        run_telemetry(
            adb, out_dir=self.root / "t", duration_s=60, interval_s=30, no_screenshot=True, cancel_event=cancel
        )
        self.assertLess(time.monotonic() - began, 10)


class PersonalRoleTests(WorkflowCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_pool("personal")

    def test_lab_only_stage_is_refused_before_lease_and_device(self) -> None:
        stages = [SAMPLE, OperationTests.LOAD]
        for role in ("personal", "unlisted"):
            if role == "unlisted":
                self.pool.write_text(json.dumps({"host": "local", "devices": []}), encoding="utf-8")
            with self.subTest(role), self.assertRaises(LockError) as caught:
                self.run_spec(stages=stages)
            self.assertEqual((caught.exception.reason, caught.exception.exit_code), ("role_forbidden", 3))
            self.assertNotIn(SERIAL, str(caught.exception))
        self.assertEqual(self.calls(), "")
        self.assertFalse(self.locks.exists())

    def test_personal_run_uses_no_exec_child_command_or_content_capture(self) -> None:
        stages = [SAMPLE, {"op": "telemetry.run", "deadline_s": 60, "duration_s": 1}]
        forbidden = AssertionError("personal devices must not reach this")
        with mock.patch.object(exec_cmd, "run_exec", side_effect=forbidden), mock.patch.object(
            exec_cmd, "build_remote_command", side_effect=forbidden
        ), mock.patch.object(lock, "run_under_lock", side_effect=forbidden), mock.patch.object(
            Adb, "screencap", side_effect=forbidden
        ), mock.patch.object(Adb, "exec_out", side_effect=forbidden):
            result = self.run_spec(stages=stages)
        self.assertEqual((result["verdict"], result["role"]), ("completed", "personal"), result)
        self.assertGreaterEqual(result["stages"][1]["output"]["records_emitted"], 1)
        self.assertTrue((self.root / "out" / "stage-02" / "timeline.jsonl").is_file())
        for word in ("screencap", "logcat", "uiautomator", "phonelab-exec"):
            self.assertNotIn(word, self.calls())
        self.assert_clean(result)


if __name__ == "__main__":
    unittest.main()
