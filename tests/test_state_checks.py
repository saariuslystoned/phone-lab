"""Allowlisted non-root state checks: closed specs, private baselines, redacted exports, fail-closed completion."""
from __future__ import annotations

import contextlib
import io
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from phonelab import journal
from phonelab.__main__ import main as cli_main
from phonelab.handoff import HANDOFF_SCHEMA, WAIT_RESTORE, WAIT_UNLOCK, OwnerHandoff
from phonelab.journal import (
    COVERED_MUTATION_KINDS,
    ENV_SESSION_JOURNAL_ID,
    STATE_CHECK_SCHEMA,
    STATE_RESULT_SCHEMA,
    VALID_STATE_CHECK_CATEGORIES,
    VALID_STATE_STATUSES,
    StateCheck,
    StateResult,
    apply_journaled_mutation,
    complete_state_checks,
    list_unresolved_journals,
    open_session_journal,
    record_state_checks,
    set_brightness,
)
from phonelab.lock import LockError, acquire_lock, lock_status, reconcile_lock, release_lock
from phonelab.receipts import build_session_receipt, format_session_summary, write_session_receipt

DEVICE = "synth-personal"
OWNER = "state-agent"
# Distinctive raw values, so a leak is unmistakable.
RAW_APP = "com.example.rawbaseline"
RAW_TIMEOUT = "987654"
RAW_DRIVER = "synthdriverlabel"

ALL_SPECS = [
    {"category": "settings", "target": "global/gpu_debug_app"},
    {"category": "settings", "target": "system/screen_off_timeout"},
    {"category": "debug_gpu_props", "target": "debug.hwui.renderer"},
    {"category": "audio_volume", "target": "music"},
    {"category": "driver_binding_identity", "target": "vulkan_hal"},
    {"category": "hud_env_absence", "target": "MANGOHUD"},
    {"category": "gpu_health", "target": "gpu"},
    {"category": "screen_lock_observation", "target": "keyguard"},
]


class FakeDevice:
    """Personal phone backend; every write is recorded in `writes`."""

    def __init__(self) -> None:
        self.lock_key = self.tag = DEVICE
        self.model = "Synth Test Phone"
        self.hardware_id = "a1b2c3d4"
        self.serial = "SYNTH_TEST_STATE_01"
        self.settings = {
            ("system", "screen_brightness"): "120",
            ("system", "screen_off_timeout"): RAW_TIMEOUT,
            ("system", "volume_music_speaker"): "8",
            ("global", "gpu_debug_app"): RAW_APP,
        }
        self.props = {"ro.hardware.vulkan": RAW_DRIVER, "debug.hwui.renderer": "skiavk"}
        self.env = {"PATH": "/system/bin", "HOME": "/"}
        self.locked = False
        self.policy: str | None = None
        self.gpu_cur: str | None = "200"
        self.offline = False
        self.commands: list[tuple[str, ...]] = []
        self.writes: list[tuple[str, ...]] = []

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>")

    def shell(self, *args: str, timeout: float = 15) -> str:
        self.commands.append(args)
        if self.offline:
            raise RuntimeError("device offline")
        if args[:2] == ("cat", "/proc/sys/kernel/random/boot_id"):
            return "boot-1\n"
        if args[:2] == ("settings", "get"):
            return self.settings.get((args[2], args[3]), "null") + "\n"
        if args[0] == "getprop":
            return self.props.get(args[1], "") + "\n"
        if args == ("env",):
            return "".join(f"{k}={v}\n" for k, v in self.env.items())
        if args == ("dumpsys", "window", "policy"):
            if self.policy is not None:
                return self.policy
            return f"    KeyguardServiceDelegate\n      showing={str(self.locked).lower()}\n"
        if args[0].startswith("for d in /sys/class/devfreq"):
            if self.gpu_cur is None:
                return ""
            base = "FILE:/sys/class/devfreq/synth-gpu"
            return f"{base}/cur_freq={self.gpu_cur}\n{base}/max_freq=900\n{base}/min_freq=100\n"
        if args[:2] == ("settings", "put"):
            self.writes.append(args)
            self.settings[(args[2], args[3])] = args[4]
            return ""
        if args[0] in ("input", "setprop", "am", "svc", "wm", "locksettings"):
            self.writes.append(args)
        return ""


class StateCheckCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lock_dir = self.root / "locks"
        self.adb = FakeDevice()
        self.jpath = self.lock_dir / f"journal-{DEVICE}.json"
        patcher = mock.patch.object(journal, "_GPU_HEALTH_INTERVAL_S", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def open_session(self) -> None:
        lease = acquire_lock(DEVICE, owner=OWNER, lock_dir=self.lock_dir, session=True, adb=self.adb, ttl_s=900)
        self.assertEqual(self.journal()["role"], "personal")
        self.assertTrue(lease["session_journal_id"])

    def journal(self) -> dict:
        return json.loads(self.jpath.read_text(encoding="utf-8"))

    def record(self, *specs: dict) -> list[dict]:
        return record_state_checks(DEVICE, list(specs), adb=self.adb, owner=OWNER, lock_dir=self.lock_dir)

    def complete(self) -> list[dict]:
        return complete_state_checks(DEVICE, adb=self.adb, lock_dir=self.lock_dir)

    def release(self) -> dict:
        return release_lock(DEVICE, owner=OWNER, lock_dir=self.lock_dir, adb=self.adb)

    def assert_no_raw_values(self, text: str) -> None:
        for raw in (RAW_APP, RAW_TIMEOUT, RAW_DRIVER, "skiavk", self.adb.serial):
            self.assertNotIn(raw, text)


class SpecValidationTests(StateCheckCase):
    def test_only_the_seven_categories_exist(self) -> None:
        self.assertEqual(
            VALID_STATE_CHECK_CATEGORIES,
            {
                "settings",
                "debug_gpu_props",
                "audio_volume",
                "driver_binding_identity",
                "hud_env_absence",
                "gpu_health",
                "screen_lock_observation",
            },
        )

    def test_bad_specs_are_refused_before_touching_device_or_journal(self) -> None:
        self.open_session()
        before = self.jpath.read_bytes()
        self.adb.commands.clear()
        bad = {
            "arbitrary settings key": {"category": "settings", "target": "system/not_allowlisted"},
            "secure namespace": {"category": "settings", "target": "secure/android_id"},
            "arbitrary property": {"category": "debug_gpu_props", "target": "debug.hwui.anything"},
            "serial property": {"category": "debug_gpu_props", "target": "ro.serialno"},
            "path": {"category": "settings", "target": "/data/local/tmp/x"},
            "traversal": {"category": "settings", "target": "system/../secure/x"},
            "semicolon": {"category": "settings", "target": "system/screen_brightness; reboot"},
            "substitution": {"category": "debug_gpu_props", "target": "$(reboot)"},
            "pipe": {"category": "hud_env_absence", "target": "MANGOHUD|sh"},
            "newline": {"category": "hud_env_absence", "target": "MANGOHUD\n"},
            "arbitrary env key": {"category": "hud_env_absence", "target": "LD_PRELOAD"},
            "unknown category": {"category": "exec", "target": "gpu"},
            "unhashable category": {"category": ["settings"], "target": "gpu"},
            "unhashable target": {"category": "settings", "target": {"a": 1}},
            "unknown stream index": {"category": "audio_volume", "target": 99},
            "boolean stream index": {"category": "audio_volume", "target": True},
            "string required": {"category": "gpu_health", "target": "gpu", "required": "false"},
            "null required": {"category": "gpu_health", "target": "gpu", "required": None},
            "missing target": {"category": "gpu_health"},
            "wrong schema": {"schema": "phonelab.state-check.v2", "category": "gpu_health", "target": "gpu"},
            "caller baseline": {"category": "gpu_health", "target": "gpu", "baseline": "healthy"},
            "not an object": "settings",
        }
        for name, spec in bad.items():
            with self.subTest(name), self.assertRaises(LockError) as ctx:
                self.record(spec)  # type: ignore[arg-type]
            self.assertEqual((ctx.exception.reason, ctx.exception.exit_code), ("invalid_state_check", 2))
            target = spec.get("target") if isinstance(spec, dict) else None
            if isinstance(target, str) and target != "gpu":
                self.assertNotIn(target, str(ctx.exception))
        for specs in ([], {}, "settings", [{"category": "gpu_health", "target": "gpu"}] * 2, [ALL_SPECS[0]] * 33):
            with self.subTest(specs=type(specs)), self.assertRaises(LockError):
                record_state_checks(DEVICE, specs, adb=self.adb, owner=OWNER, lock_dir=self.lock_dir)  # type: ignore[arg-type]
        self.assertEqual(self.adb.commands, [])
        self.assertEqual(self.jpath.read_bytes(), before)

    def test_records_are_versioned_and_stream_index_becomes_its_name(self) -> None:
        self.open_session()
        [record] = self.record({"schema": STATE_CHECK_SCHEMA, "category": "audio_volume", "target": 3})
        self.assertEqual(
            record,
            {
                "schema": STATE_CHECK_SCHEMA,
                "check_id": "sc-1",
                "category": "audio_volume",
                "target": "music",
                "required": True,
            },
        )
        with self.assertRaises(ValueError):
            StateCheck("/tmp/x", "gpu_health", "gpu")

    def test_requires_an_open_session_journal(self) -> None:
        with self.assertRaises(LockError) as ctx:
            self.record(ALL_SPECS[0])
        self.assertEqual(ctx.exception.exit_code, 3)
        with self.assertRaises(LockError):
            self.complete()

    def test_completion_with_no_recorded_checks_is_refused(self) -> None:
        self.open_session()
        with self.assertRaises(LockError) as ctx:
            self.complete()
        self.assertEqual(ctx.exception.reason, "journal_required")


    def test_nested_run_is_gated_on_its_own_journal(self) -> None:
        self.open_session()
        self.record(ALL_SPECS[1])
        outer = self.journal()
        child = open_session_journal(
            DEVICE, owner=OWNER, generation=outer["generation"], mode="child", lock_dir=self.lock_dir, adb=self.adb
        )
        env = {ENV_SESSION_JOURNAL_ID: child["journal_id"]}
        with self.assertRaises(LockError):
            complete_state_checks(DEVICE, adb=self.adb, lock_dir=self.lock_dir, env=env)
        record_state_checks(
            DEVICE, [ALL_SPECS[2]], adb=self.adb, owner=OWNER, lock_dir=self.lock_dir, env=env
        )
        [result] = complete_state_checks(DEVICE, adb=self.adb, lock_dir=self.lock_dir, env=env)
        self.assertEqual(result["category"], "debug_gpu_props")


class PrivacyTests(StateCheckCase):
    def test_raw_baselines_stay_in_the_private_journal(self) -> None:
        self.open_session()
        records = self.record(*ALL_SPECS)
        self.assertEqual(stat.S_IMODE(self.jpath.stat().st_mode), 0o600)
        baselines = {e["target"]: e["baseline_value"] for e in self.journal()["state_checks"]}
        self.assertEqual(baselines["global/gpu_debug_app"], RAW_APP)
        self.assertEqual(baselines["system/screen_off_timeout"], RAW_TIMEOUT)
        self.assertEqual(baselines["vulkan_hal"], RAW_DRIVER)

        results = self.complete()
        self.assertEqual({r["status"] for r in results}, {"restored"})
        self.assertEqual(len(results), len(ALL_SPECS))
        for result in results:
            self.assertEqual(set(result), {"schema", "check_id", "category", "required", "status"})
            self.assertEqual(result["schema"], STATE_RESULT_SCHEMA)

        receipt = build_session_receipt(
            workload="w", variant="A", teardown_disposition="restored", state_checks=results
        )
        self.assertTrue(receipt["state_checks"]["complete"])
        written = write_session_receipt(receipt, self.root / "out")
        exported = written["receipt_json"].read_text() + written["summary_txt"].read_text()
        self.assertIn("state_checks: complete", exported)
        self.assert_no_raw_values(exported)
        self.assert_no_raw_values(json.dumps([records, results]))
        self.assert_no_raw_values(json.dumps(list_unresolved_journals(self.lock_dir, DEVICE)))
        self.assert_no_raw_values(json.dumps(lock_status(DEVICE, lock_dir=self.lock_dir)))

        released = self.release()
        self.assertEqual(released["journal_summaries"][0]["state_checks"], results)
        self.assert_no_raw_values(json.dumps(released))
        self.assertFalse(self.jpath.exists())

    def test_handoff_payload_and_retained_reason_have_no_raw_values(self) -> None:
        self.open_session()
        self.record(*ALL_SPECS)
        self.adb.settings[("global", "gpu_debug_app")] = RAW_APP + ".changed"
        with self.assertRaises(OwnerHandoff) as ctx:
            self.release()
        self.assert_no_raw_values(json.dumps(ctx.exception.to_payload()) + ctx.exception.format_text())
        self.assertEqual(stat.S_IMODE(self.jpath.stat().st_mode), 0o600)
        self.assert_no_raw_values(json.dumps(list_unresolved_journals(self.lock_dir, DEVICE)))

    def test_receipt_refuses_anything_beyond_a_redacted_status(self) -> None:
        good = StateResult("sc-1", "settings", True, "restored").to_record()
        bad = [
            {**good, "baseline_value": RAW_TIMEOUT},
            {**good, "status": RAW_TIMEOUT},
            {**good, "category": RAW_APP},
            {**good, "check_id": "/data/x"},
            {**good, "schema": "other"},
            {k: v for k, v in good.items() if k != "required"},
        ]
        for item in bad:
            with self.subTest(item=item), self.assertRaises(ValueError) as ctx:
                build_session_receipt(workload="w", variant="A", state_checks=[item])
            self.assert_no_raw_values(str(ctx.exception))
        for items in ([], [good, good]):
            with self.assertRaises(ValueError):
                build_session_receipt(workload="w", variant="A", state_checks=items)


class CompletionTests(StateCheckCase):
    def assert_blocked(self, code: str, status: str) -> OwnerHandoff:
        """The proof gate and the teardown gate must agree, and teardown must keep the journal."""
        with self.assertRaises(OwnerHandoff) as gate:
            self.complete()
        with self.assertRaises(OwnerHandoff) as teardown:
            self.release()
        for exc in (gate.exception, teardown.exception):
            payload = exc.to_payload(command="lock release")
            self.assertEqual((payload["schema"], payload["exit_code"]), (HANDOFF_SCHEMA, 20))
            self.assertEqual(payload["handoff_code"], code)
            self.assertEqual(payload["details"]["role"], "personal")
            self.assertEqual([c["status"] for c in payload["details"]["blocked_checks"]], [status])
        self.assertEqual(self.journal()["status"], "wait_restore")
        return teardown.exception

    def test_required_drift_blocks_until_the_owner_restores_it(self) -> None:
        self.open_session()
        self.record(ALL_SPECS[1])
        self.adb.settings[("system", "screen_off_timeout")] = "1"
        self.assert_blocked(WAIT_RESTORE, "drifted")
        self.assertEqual(self.adb.writes, [])
        self.adb.settings[("system", "screen_off_timeout")] = RAW_TIMEOUT
        self.assertTrue(self.release()["released"])

    def test_required_unsupported_blocks(self) -> None:
        self.open_session()
        self.record(ALL_SPECS[4])
        del self.adb.props["ro.hardware.vulkan"]
        self.assert_blocked(WAIT_RESTORE, "unsupported")

    def test_required_unverifiable_blocks(self) -> None:
        self.open_session()
        self.record(ALL_SPECS[6])
        self.adb.gpu_cur = None
        self.assert_blocked(WAIT_RESTORE, "unverifiable")

    def test_gpu_wedge_and_overlay_env_are_drift(self) -> None:
        for spec, breakage in (
            (ALL_SPECS[6], lambda: setattr(self.adb, "gpu_cur", "900")),
            (ALL_SPECS[5], lambda: self.adb.env.update(MANGOHUD="1")),
        ):
            with self.subTest(spec=spec["category"]):
                self.setUp()
                self.open_session()
                self.record(spec)
                breakage()
                self.assert_blocked(WAIT_RESTORE, "drifted")

    def test_offline_or_swapped_device_proves_nothing(self) -> None:
        self.open_session()
        self.record(ALL_SPECS[1])
        other = FakeDevice()
        other.hardware_id = "ffffffff"
        self.adb.offline = True
        for adb in (None, self.adb, other):
            with self.subTest(adb=adb), self.assertRaises(OwnerHandoff) as ctx:
                complete_state_checks(DEVICE, adb=adb, lock_dir=self.lock_dir)
            self.assertEqual(ctx.exception.details["blocked_checks"][0]["status"], "unverifiable")
        with self.assertRaises(OwnerHandoff):
            release_lock(DEVICE, owner=OWNER, lock_dir=self.lock_dir, adb=None)
        self.assertTrue(self.jpath.exists())

    def test_optional_checks_report_but_do_not_block(self) -> None:
        self.adb.gpu_cur = None
        self.adb.policy = "no keyguard section\n"
        self.open_session()
        self.record(*({**spec, "required": False} for spec in ALL_SPECS))
        self.adb.settings[("system", "screen_off_timeout")] = "1"
        statuses = {r["check_id"]: r["status"] for r in self.release()["journal_summaries"][0]["state_checks"]}
        self.assertEqual(statuses["sc-1"], "restored")
        self.assertEqual(statuses["sc-2"], "drifted")
        self.assertEqual(statuses["sc-7"], "unverifiable")
        self.assertEqual(statuses["sc-8"], "unsupported")
        self.assertFalse(self.jpath.exists())

    def test_required_check_without_a_usable_baseline_is_refused(self) -> None:
        self.adb.gpu_cur = None
        self.adb.props.clear()
        self.adb.env["MANGOHUD"] = "1"
        self.open_session()
        for spec in (ALL_SPECS[4], ALL_SPECS[5], ALL_SPECS[6]):
            with self.subTest(spec=spec["category"]), self.assertRaises(LockError) as ctx:
                self.record(spec)
            self.assertEqual((ctx.exception.reason, ctx.exception.exit_code), ("state_check_baseline", 3))
        self.assertNotIn("state_checks", self.journal())

    def test_unset_setting_is_a_real_baseline(self) -> None:
        self.open_session()
        self.record({"category": "settings", "target": "global/gpu_debug_layers"})
        self.assertEqual(self.complete()[0]["status"], "restored")
        self.adb.settings[("global", "gpu_debug_layers")] = "layer"
        self.assert_blocked(WAIT_RESTORE, "drifted")

    def test_checks_run_after_the_journal_restores_its_own_mutations(self) -> None:
        self.open_session()
        spec = {"category": "settings", "target": "system/screen_brightness"}
        self.record(spec)
        set_brightness(self.adb, 42, owner=OWNER, lock_dir=self.lock_dir)
        with self.assertRaises(OwnerHandoff):
            self.complete()
        with self.assertRaises(LockError) as dup:
            self.record(spec)
        self.assertEqual(dup.exception.reason, "invalid_state_check")
        self.assertEqual(self.release()["journal_summaries"][0]["state_checks"][0]["status"], "restored")

    def test_baseline_after_mutation_is_refused(self) -> None:
        self.open_session()
        set_brightness(self.adb, 42, owner=OWNER, lock_dir=self.lock_dir)
        with self.assertRaises(LockError) as ctx:
            self.record({"category": "settings", "target": "system/screen_brightness"})
        self.assertEqual(ctx.exception.reason, "baseline_after_mutation")

    def test_tampered_journal_entry_fails_closed(self) -> None:
        self.open_session()
        self.record(ALL_SPECS[1])
        data = self.journal()
        data["state_checks"][0]["required"] = None
        self.jpath.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(LockError) as ctx:
            self.complete()
        self.assertEqual(ctx.exception.reason, "journal_corrupt")
        with self.assertRaises(OwnerHandoff):
            self.release()
        self.assertTrue(self.jpath.exists())

    def test_receipt_cannot_claim_a_finished_teardown(self) -> None:
        for status in VALID_STATE_STATUSES[1:]:
            item = StateResult("sc-1", "gpu_health", True, status).to_record()
            for disposition in ("restored", "not_required", "owner_edit_preserved"):
                with self.subTest(status=status, disposition=disposition), self.assertRaises(ValueError):
                    build_session_receipt(
                        workload="w", variant="A", teardown_disposition=disposition, state_checks=[item]
                    )
            receipt = build_session_receipt(
                workload="w", variant="A", teardown_disposition="wait_restore", state_checks=[item]
            )
            self.assertFalse(receipt["state_checks"]["complete"])


class PersonalRoleTests(StateCheckCase):
    def test_state_checks_never_write_to_the_device(self) -> None:
        self.open_session()
        self.record(*ALL_SPECS)
        self.complete()
        self.adb.locked = True
        with self.assertRaises(OwnerHandoff):
            self.release()
        self.assertEqual(self.adb.writes, [])

    def test_mutation_attempts_are_refused(self) -> None:
        self.assertEqual(
            COVERED_MUTATION_KINDS,
            {
                "music_volume",
                "music_mute",
                "brightness",
                "brightness_mode",
                "accelerometer_rotation",
                "user_rotation",
                "stay_awake",
                "wake",
            },
        )
        self.open_session()
        for field in ("value", "restore", "auto_unlock"):
            with self.subTest(field=field), self.assertRaises(LockError):
                self.record({**ALL_SPECS[7], field: "1"})
        for category in VALID_STATE_CHECK_CATEGORIES:
            with self.subTest(category=category), self.assertRaises(LockError) as ctx:
                apply_journaled_mutation(self.adb, category, "1", owner=OWNER, lock_dir=self.lock_dir)
            self.assertEqual(ctx.exception.reason, "unsupported_mutation")
        shell = journal._ReadOnlyShell(self.adb)
        self.adb.commands.clear()
        for argv in (
            ("settings", "put", "system", "screen_brightness", "1"),
            ("settings", "get", "secure", "android_id"),
            ("setprop", "debug.hwui.renderer", "x"),
            ("input", "keyevent", "KEYCODE_WAKEUP"),
            ("wm", "dismiss-keyguard"),
            ("env", "sh"),
        ):
            with self.subTest(argv=argv), self.assertRaises(LockError) as ctx:
                shell.shell(*argv)
            self.assertEqual((ctx.exception.reason, ctx.exception.exit_code), ("mutation_refused", 3))
        self.assertEqual(self.adb.commands, [])
        self.assertEqual(self.adb.writes, [])

    def test_locked_screen_waits_for_the_owner_then_recovers(self) -> None:
        self.open_session()
        self.record(ALL_SPECS[1], ALL_SPECS[7])
        self.adb.locked = True
        with self.assertRaises(OwnerHandoff) as ctx:
            self.release()
        self.assertEqual(ctx.exception.code, WAIT_UNLOCK)
        self.assertIn("by hand", ctx.exception.resume_instruction)
        self.assertEqual(self.adb.writes, [])
        self.adb.locked = False
        self.release()
        self.assertFalse(self.jpath.exists())

    def test_cli_release_emits_the_exit_20_payload(self) -> None:
        self.open_session()
        self.record(ALL_SPECS[7])
        self.adb.locked = True
        out = io.StringIO()
        with mock.patch("phonelab.__main__.Adb") as adb_cls, contextlib.redirect_stdout(out):
            adb_cls.return_value.resolve.return_value = self.adb
            rc = cli_main(
                ["lock", "release", "--serial", self.adb.serial, "--owner", OWNER]
                + ["--lock-dir", str(self.lock_dir), "--json"]
            )
        payload = json.loads(out.getvalue())
        self.assertEqual((rc, payload["exit_code"], payload["handoff_code"]), (20, 20, WAIT_UNLOCK))
        self.assertTrue(payload["requires_human"])
        self.assertNotIn(self.adb.serial, out.getvalue())

    def test_reconcile_after_an_expired_lease_uses_the_same_gate(self) -> None:
        self.open_session()
        self.record(ALL_SPECS[7])
        lock_path = next(p for p in self.lock_dir.glob("*.json") if "expires_at" in p.read_text(encoding="utf-8"))
        lease = json.loads(lock_path.read_text(encoding="utf-8"))
        lease.update({k: 1.0 for k in lease if k.startswith("expires_at_")}, expires_at="2001-01-01T00:00:00Z")
        lock_path.write_text(json.dumps(lease), encoding="utf-8")
        args = {"owner": OWNER, "reason": "verified state", "lock_dir": self.lock_dir, "adb": self.adb}
        self.adb.locked = True
        with self.assertRaises(OwnerHandoff) as ctx:
            reconcile_lock(DEVICE, **args)
        self.assertEqual(ctx.exception.code, WAIT_UNLOCK)
        self.adb.locked = False
        reconcile_lock(DEVICE, **args)
        self.assertFalse(self.jpath.exists())

    def test_required_screen_check_on_a_locked_phone_waits_up_front(self) -> None:
        self.adb.locked = True
        self.open_session()
        with self.assertRaises(OwnerHandoff) as ctx:
            self.record(ALL_SPECS[7])
        self.assertEqual(ctx.exception.code, WAIT_UNLOCK)
        self.assertEqual(self.adb.writes, [])
        self.record({**ALL_SPECS[7], "required": False})
        self.assertEqual(self.complete()[0]["status"], "restored")


class LegacyReceiptTests(unittest.TestCase):
    def test_receipt_without_state_checks_is_unchanged(self) -> None:
        receipt = build_session_receipt(workload="w", variant="A", teardown_disposition="restored")
        self.assertEqual(
            set(receipt),
            {
                "schema",
                "schema_version",
                "run_id",
                "workload",
                "variant",
                "timing",
                "artifacts",
                "capabilities",
                "thermals",
                "faults",
                "verification_claims",
                "teardown",
                "redaction",
                "runtime_provenance",
            },
        )
        self.assertEqual((receipt["schema"], receipt["schema_version"]), ("phonelab.session-receipt.v1", "1.0.0"))
        self.assertNotIn("state_checks", format_session_summary(receipt))


if __name__ == "__main__":
    unittest.main()
