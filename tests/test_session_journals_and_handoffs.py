"""Comprehensive unit & integration tests for D8 (session journals), D9 (personal-role recovery), and D10 (exit-20 handoffs)."""
from __future__ import annotations

import contextlib
import io
import json
import os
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
from phonelab.devices import DeviceRecord
from phonelab.handoff import (
    HANDOFF_SCHEMA,
    MAX_CONFIRMATION_ATTEMPTS,
    OWNER_HANDOFF_EXIT_CODE,
    VALID_HANDOFF_CODES,
    WAIT_AUTH,
    WAIT_RESTORE,
    WAIT_RSA,
    WAIT_SETUP_WIZARD,
    WAIT_UNLOCK,
    WAIT_USB_REPLUG,
    OwnerHandoff,
    confirm_once_or_handoff,
    handoff_for_adb_state,
)
from phonelab.journal import (
    ENV_SESSION_JOURNAL_ID,
    SESSION_TTL_GUIDANCE,
    apply_journaled_mutation,
    get_active_journal,
    list_unresolved_journals,
    open_session_journal,
    preflight_storage_and_thermal,
    record_owned_file,
    record_owned_process,
    recover_device_journals,
    resolve_device_role,
    set_brightness,
    set_brightness_mode,
    set_music_mute,
    set_music_volume,
    set_rotation,
    set_stay_awake,
    set_wake,
)
from phonelab.lock import (
    ENV_LEASE_DEVICE,
    ENV_LEASE_GENERATION,
    ENV_LEASE_OWNER,
    ENV_LEASE_TOKEN,
    LockError,
    acquire_lock,
    device_guard,
    lock_status,
    reconcile_lock,
    release_lock,
    run_under_lock,
)
from phonelab.registry import verify_typed_spec_parity
from phonelab.vitals import BrightnessGuard

REPO_ROOT = Path(__file__).resolve().parent.parent
SYNTH_SERIAL = "SYNTH_TEST_JOURNAL_01"


class MockSettingsAdb:
    """In-memory mock Android device backend enforcing identity, boot_id, storage, thermals, and settings."""

    def __init__(
        self,
        *,
        lock_key: str = "synth-personal",
        hardware_id: str = "a1b2c3d4",
        boot_id: str = "boot-gen-1",
        free_kib: int = 512 * 1024,
        thermal_status: int = 1,
        battery_temp_tenths: int = 310,
        disconnected: bool = False,
        unreadable_keys: set[str] | None = None,
        fail_write_keys: set[str] | None = None,
    ) -> None:
        self.lock_key = lock_key
        self.tag = lock_key
        self.device_codename = lock_key
        self.model = "Synth Test Phone"
        self.hardware_id = hardware_id
        self.serial = SYNTH_SERIAL
        self.boot_id = boot_id
        self.free_kib = free_kib
        self.thermal_status = thermal_status
        self.battery_temp_tenths = battery_temp_tenths
        self.disconnected = disconnected
        self.unreadable_keys = set(unreadable_keys or ())
        self.fail_write_keys = set(fail_write_keys or ())
        self.settings: dict[tuple[str, str], str] = {
            ("system", "screen_brightness"): "120",
            ("system", "screen_brightness_mode"): "1",
            ("system", "volume_music_speaker"): "8",
            ("system", "volume_music_mute"): "0",
            ("system", "accelerometer_rotation"): "1",
            ("system", "user_rotation"): "0",
            ("global", "stay_on_while_plugged_in"): "0",
        }
        self.wakefulness = "Asleep"
        self.files: set[str] = {"/data/local/tmp/owner-keep.txt"}
        self.killed_pids: list[int] = []
        self.commands: list[tuple[str, ...]] = []
        self.ps_out = ""

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>")

    def shell(self, *args: str, timeout: float = 15) -> str:
        self.commands.append(args)
        if self.disconnected:
            raise RuntimeError("device offline")
        if args[:2] == ("cat", "/proc/sys/kernel/random/boot_id"):
            return self.boot_id + "\n"
        if args[:3] == ("df", "-k", "/data/local/tmp"):
            return (
                "Filesystem 1K-blocks Used Available Use% Mounted on\n"
                f"/dev/block/dm-0 10000000 5000000 {self.free_kib} 50% /data\n"
            )
        if args[:2] == ("dumpsys", "thermalservice"):
            return f"Thermal Status: {self.thermal_status}\n"
        if args[:2] == ("dumpsys", "battery"):
            return f"  temperature: {self.battery_temp_tenths}\n  status: 3\n  level: 80\n"
        if args[:2] == ("dumpsys", "power"):
            if "wakefulness" in self.unreadable_keys:
                raise RuntimeError("power service unavailable")
            return f"  mWakefulness={self.wakefulness}\n"
        if args[:2] == ("settings", "get") and len(args) == 4:
            ns, key = args[2], args[3]
            if key in self.unreadable_keys:
                raise RuntimeError(f"cannot read {key}")
            return self.settings.get((ns, key), "null") + "\n"
        if args[:2] == ("settings", "put") and len(args) == 5:
            ns, key, val = args[2], args[3], args[4]
            if key in self.fail_write_keys:
                raise RuntimeError(f"cannot write {key}")
            self.settings[(ns, key)] = val
            return ""
        if args[:2] == ("input", "keyevent") and len(args) == 3:
            if "wakefulness" in self.fail_write_keys:
                raise RuntimeError("input failed")
            if args[2] == "KEYCODE_WAKEUP":
                self.wakefulness = "Awake"
            elif args[2] == "KEYCODE_SLEEP":
                self.wakefulness = "Asleep"
            return ""
        if args[:2] == ("kill", "-TERM") and len(args) == 3:
            self.killed_pids.append(int(args[2]))
            return ""
        if len(args) == 1 and args[0].startswith("rm -f -- '"):
            literal = args[0][len("rm -f -- '") : -1].replace("'\"'\"'", "'")
            self.files.discard(literal)
            return ""
        if args[:2] == ("ps", "-A"):
            return self.ps_out
        return ""


def _write_pool(path: Path, devices: list[dict], *, host: str = "local") -> Path:
    path.write_text(json.dumps({"host": host, "devices": devices}), encoding="utf-8")
    return path


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


class D8SessionJournalTests(unittest.TestCase):
    def test_covered_mutations_refused_without_session_journal_with_d6_hints(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            adb = MockSettingsAdb()

            # 1. Unleased call -> refused (exit 3) with D6 next_action
            with self.assertRaises(LockError) as ctx_unleased:
                set_brightness(adb, 50, lock_dir=lock_dir)
            self.assertEqual(ctx_unleased.exception.exit_code, 3)
            self.assertEqual(ctx_unleased.exception.reason, "journal_required")
            self.assertIn("lock run", ctx_unleased.exception.next_action)
            self.assertIn("--session", ctx_unleased.exception.next_action)
            self.assertEqual(adb.settings[("system", "screen_brightness")], "120")

            # 2. D4 auto_short lease -> refused (exit 3)
            with device_guard(adb, owner="auto-caller", lock_dir=lock_dir, command="tap"):
                with self.assertRaises(LockError) as ctx_short:
                    set_music_volume(adb, 2, lock_dir=lock_dir)
                self.assertEqual(ctx_short.exception.exit_code, 3)
                self.assertEqual(ctx_short.exception.reason, "journal_required")
                self.assertIn("lock run", ctx_short.exception.next_action)

            # 3. Persistent lease acquired WITHOUT --session -> refused (exit 3)
            acquire_lock("synth-personal", owner="p-agent", lock_dir=lock_dir, ttl_s=300)
            with self.assertRaises(LockError) as ctx_nosess:
                set_stay_awake(adb, 3, owner="p-agent", lock_dir=lock_dir)
            self.assertEqual(ctx_nosess.exception.exit_code, 3)
            self.assertEqual(ctx_nosess.exception.reason, "session_journal_required")
            self.assertIn("--session", ctx_nosess.exception.next_action)
            release_lock("synth-personal", owner="p-agent", lock_dir=lock_dir)

    def test_persistent_session_covers_all_mutations_durably_and_restores_reverse_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            adb = MockSettingsAdb()
            lease = acquire_lock("synth-personal", owner="sess-1", lock_dir=lock_dir, session=True, adb=adb, ttl_s=900)
            self.assertEqual(lease["mode"], "session")
            self.assertTrue(lease["session_journal_id"])
            self.assertIn("No background daemon", lease["session_ttl_guidance"])
            self.assertIn("lock renew", SESSION_TTL_GUIDANCE)

            jpath = lock_dir / "journal-synth-personal.json"
            self.assertEqual(stat.S_IMODE(jpath.stat().st_mode), 0o600)

            pending_seen: list[str] = []

            def _capture_pending(entry: dict) -> None:
                data = json.loads(jpath.read_text(encoding="utf-8"))
                matched = [m for m in data["mutations"] if m["op_id"] == entry["op_id"]]
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0]["state"], "pending")
                self.assertEqual(matched[0]["device_identity"]["hardware_id"], adb.hardware_id)
                self.assertEqual(matched[0]["boot_id"], adb.boot_id)
                self.assertEqual(matched[0]["generation"], lease["generation"])
                pending_seen.append(entry["kind"])

            set_music_volume(adb, 3, owner="sess-1", lock_dir=lock_dir, after_pending_hook=_capture_pending)
            set_music_mute(adb, True, owner="sess-1", lock_dir=lock_dir)
            set_brightness_mode(adb, 0, owner="sess-1", lock_dir=lock_dir)
            set_brightness(adb, 42, owner="sess-1", lock_dir=lock_dir)
            set_rotation(adb, auto_rotate=False, user_rotation=1, owner="sess-1", lock_dir=lock_dir)
            set_stay_awake(adb, 3, owner="sess-1", lock_dir=lock_dir)
            set_wake(adb, True, owner="sess-1", lock_dir=lock_dir)

            self.assertEqual(pending_seen, ["music_volume"])
            # All mutations tracked as applied with exact original values
            jdata = get_active_journal("synth-personal", lock_dir=lock_dir)
            assert jdata is not None
            self.assertEqual(len(jdata["mutations"]), 8)
            self.assertTrue(all(m["state"] == "applied" for m in jdata["mutations"]))

            # Record one owned device file and one owned host file + leave decoy files untouched
            decoy_host = Path(tmp) / "decoy.txt"
            decoy_host.write_text("keep-me", encoding="utf-8")
            owned_host = Path(tmp) / "run-owned.tmp"
            owned_host.write_text("temp", encoding="utf-8")
            import hashlib

            owned_sha = hashlib.sha256(b"temp").hexdigest()
            record_owned_file("synth-personal", path=str(owned_host), scope="host", sha256=owned_sha, owner="sess-1", lock_dir=lock_dir)
            adb.files.add("/data/local/tmp/run-owned-file.txt")
            record_owned_file("synth-personal", path="/data/local/tmp/run-owned-file.txt", scope="device", owner="sess-1", lock_dir=lock_dir)
            record_owned_process("synth-personal", pid=4242, name="helper-proc", kind="device", owner="sess-1", lock_dir=lock_dir)

            # Release finalizes journal cleanly
            rel = release_lock("synth-personal", owner="sess-1", lock_dir=lock_dir, adb=adb)
            self.assertTrue(rel["released"])
            self.assertFalse(jpath.exists())
            self.assertEqual(adb.settings[("system", "screen_brightness")], "120")
            self.assertEqual(adb.settings[("system", "screen_brightness_mode")], "1")
            self.assertEqual(adb.settings[("system", "volume_music_speaker")], "8")
            self.assertEqual(adb.settings[("system", "volume_music_mute")], "0")
            self.assertEqual(adb.settings[("system", "accelerometer_rotation")], "1")
            self.assertEqual(adb.settings[("system", "user_rotation")], "0")
            self.assertEqual(adb.settings[("global", "stay_on_while_plugged_in")], "0")
            self.assertEqual(adb.wakefulness, "Asleep")
            self.assertEqual(adb.killed_pids, [4242])
            self.assertNotIn("/data/local/tmp/run-owned-file.txt", adb.files)
            self.assertIn("/data/local/tmp/owner-keep.txt", adb.files)
            self.assertFalse(owned_host.exists())
            self.assertTrue(decoy_host.exists())

            # Reverse restoration order verified: last setting written back before first
            put_keys = [c[3] for c in adb.commands if c[:2] == ("settings", "put")]
            # First 7 puts are forward mutations, last 7 are reverse restores
            self.assertEqual(put_keys[7:], list(reversed(put_keys[:7])))

    def test_nested_lock_run_inside_session_stacks_child_journal_without_finalizing_outer(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            adb = MockSettingsAdb(lock_key="synth-lab")
            outer = acquire_lock("synth-lab", owner="outer-agent", lock_dir=lock_dir, session=True, adb=adb, ttl_s=900)
            outer_jid = outer["session_journal_id"]

            # Outer session sets brightness to 180
            set_brightness(adb, 180, owner="outer-agent", lock_dir=lock_dir)
            self.assertEqual(adb.settings[("system", "screen_brightness")], "180")

            # Nested lock run inherits outer session and mutates brightness to 55 via child journal
            seen_file = Path(tmp) / "seen.json"
            child_code = textwrap.dedent(
                f"""
                import json, os
                from pathlib import Path
                from phonelab.journal import get_active_journal
                jid = os.environ.get({ENV_SESSION_JOURNAL_ID!r})
                j = get_active_journal("synth-lab", lock_dir={str(lock_dir)!r}, journal_id=jid)
                Path({str(seen_file)!r}).write_text(json.dumps({{
                    "jid": jid,
                    "mode": j["mode"],
                    "parent": j["parent_journal_id"],
                    "gen": j["generation"],
                }}))
                """
            )
            # Run nested lock_run and mutate inside child journal explicitly via hook/command
            with mock.patch("phonelab.journal._read_setting_value", side_effect=lambda a, s: a.settings.get((s.namespace, s.key))):
                res = run_under_lock(
                    "synth-lab",
                    [sys.executable, "-c", child_code],
                    owner="outer-agent",
                    lock_dir=lock_dir,
                    adb=adb,
                    install_signal_handlers=False,
                )
            self.assertTrue(res["ok"])
            self.assertTrue(res["nested"])
            self.assertEqual(res["journal_mode"], "child")
            self.assertTrue(res["journal_finalized"])
            seen = json.loads(seen_file.read_text(encoding="utf-8"))
            self.assertNotEqual(seen["jid"], outer_jid)
            self.assertEqual(seen["mode"], "child")
            self.assertEqual(seen["parent"], outer_jid)
            self.assertEqual(seen["gen"], outer["generation"])

            # Outer session journal is STILL open and lease is STILL held!
            outer_after = get_active_journal("synth-lab", lock_dir=lock_dir, journal_id=outer_jid)
            self.assertIsNotNone(outer_after)
            self.assertEqual(outer_after["status"], "open")
            self.assertTrue(lock_status("synth-lab", lock_dir=lock_dir)["locked"])

            # Now simulate an explicit child journal mutating brightness 180 -> 45 and finalizing back to 180
            child_j = open_session_journal(
                "synth-lab",
                owner="outer-agent",
                generation=outer["generation"],
                mode="child",
                lock_dir=lock_dir,
                adb=adb,
                role="lab",
                parent_journal_id=outer_jid,
            )
            set_brightness(adb, 45, owner="outer-agent", lock_dir=lock_dir, journal_id=child_j["journal_id"])
            self.assertEqual(adb.settings[("system", "screen_brightness")], "45")
            from phonelab.journal import finalize_journal

            c_fin = finalize_journal("synth-lab", lock_dir=lock_dir, journal_id=child_j["journal_id"], adb=adb)
            self.assertTrue(c_fin["finalized"])
            # Restored back to outer session's applied value (180), NOT original (120)!
            self.assertEqual(adb.settings[("system", "screen_brightness")], "180")
            self.assertEqual(get_active_journal("synth-lab", lock_dir=lock_dir, journal_id=outer_jid)["status"], "open")

            # Releasing outer session restores 180 -> 120
            rel = release_lock("synth-lab", owner="outer-agent", lock_dir=lock_dir, adb=adb)
            self.assertTrue(rel["released"])
            self.assertEqual(adb.settings[("system", "screen_brightness")], "120")

    def test_concurrent_release_and_mutation_serialization(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            adb = MockSettingsAdb()
            acquire_lock("synth-personal", owner="conc-1", lock_dir=lock_dir, session=True, adb=adb)

            entered_write = threading.Event()
            allow_write = threading.Event()
            errors: list[BaseException] = []
            release_done = threading.Event()

            def _slow_writer(a, spec, val):
                entered_write.set()
                allow_write.wait(timeout=3.0)
                a.settings[(spec.namespace, spec.key)] = val

            def _mutator():
                try:
                    apply_journaled_mutation(
                        adb,
                        "brightness",
                        60,
                        owner="conc-1",
                        lock_dir=lock_dir,
                        value_writer=_slow_writer,
                    )
                except BaseException as exc:
                    errors.append(exc)

            def _releaser():
                try:
                    release_lock("synth-personal", owner="conc-1", lock_dir=lock_dir, adb=adb, drain_timeout_s=3.0)
                finally:
                    release_done.set()

            t_mut = threading.Thread(target=_mutator)
            t_mut.start()
            self.assertTrue(entered_write.wait(timeout=2.0))

            t_rel = threading.Thread(target=_releaser)
            t_rel.start()

            # Wait until journal transitions to finalizing
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                j = get_active_journal("synth-personal", lock_dir=lock_dir)
                if j and j.get("status") == "finalizing":
                    break
                time.sleep(0.01)

            # New mutation attempted while finalization is active MUST be rejected immediately
            with self.assertRaises(LockError) as ctx_rej:
                set_music_volume(adb, 1, owner="conc-1", lock_dir=lock_dir)
            self.assertEqual(ctx_rej.exception.reason, "journal_finalizing")

            # Let in-flight mutation finish; release must drain and restore brightness cleanly!
            allow_write.set()
            t_mut.join(timeout=3.0)
            t_rel.join(timeout=3.0)
            self.assertEqual(errors, [])
            self.assertTrue(release_done.is_set())
            self.assertEqual(adb.settings[("system", "screen_brightness")], "120")
            self.assertFalse(list_unresolved_journals(lock_dir, "synth-personal"))

    def test_preflight_storage_thermal_and_non_restorable_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            low_storage_adb = MockSettingsAdb(free_kib=1024)  # 1 MiB < 50 MiB
            acquire_lock("synth-personal", owner="pf-1", lock_dir=lock_dir, session=True, adb=low_storage_adb)

            with self.assertRaises(LockError) as ctx_st:
                set_brightness(low_storage_adb, 50, owner="pf-1", lock_dir=lock_dir)
            self.assertEqual(ctx_st.exception.reason, "insufficient_storage")
            self.assertEqual(low_storage_adb.settings[("system", "screen_brightness")], "120")

            hot_adb = MockSettingsAdb(thermal_status=4, battery_temp_tenths=480)
            with self.assertRaises(LockError) as ctx_th:
                preflight_storage_and_thermal(hot_adb)
            self.assertEqual(ctx_th.exception.reason, "thermal_limit")

            ok_adb = MockSettingsAdb(unreadable_keys={"screen_brightness"})
            with self.assertRaises(LockError) as ctx_nr:
                set_brightness(ok_adb, 50, owner="pf-1", lock_dir=lock_dir)
            self.assertEqual(ctx_nr.exception.reason, "non_restorable")

            with self.assertRaises(LockError) as ctx_flag:
                apply_journaled_mutation(ok_adb, "brightness", 50, owner="pf-1", lock_dir=lock_dir, restorable=False)
            self.assertEqual(ctx_flag.exception.reason, "non_restorable")

    def test_incomplete_release_exits_20_never_0_even_with_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            adb = MockSettingsAdb()
            acquire_lock("synth-personal", owner="rel-fail", lock_dir=lock_dir, session=True, adb=adb)
            set_brightness(adb, 55, owner="rel-fail", lock_dir=lock_dir)

            # Simulate disconnect during release via CLI (adb=None) -> exit 20, NEVER 0!
            with mock.patch("phonelab.__main__._resolve_adb", side_effect=Exception("nope")):
                pass
            rc, out, _ = _run_cli([
                "lock", "release", "--device-key", "synth-personal",
                "--owner", "rel-fail", "--lock-dir", str(lock_dir), "--force", "--json",
            ])
            self.assertEqual(rc, OWNER_HANDOFF_EXIT_CODE)
            payload = json.loads(out)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["handoff_code"], WAIT_RESTORE)
            self.assertEqual(payload["exit_code"], 20)
            self.assertTrue(list_unresolved_journals(lock_dir, "synth-personal"))

    def test_lock_reconcile_checks_retained_journals_before_clearing_expired_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            adb = MockSettingsAdb()
            acquire_lock("synth-personal", owner="exp-agent", lock_dir=lock_dir, session=True, adb=adb, ttl_s=0.05)
            set_brightness(adb, 44, owner="exp-agent", lock_dir=lock_dir)
            time.sleep(0.08)

            # Without device connectivity, reconcile MUST retain journal and raise WAIT_RESTORE (exit 20)
            with self.assertRaises(OwnerHandoff) as ctx_ho:
                reconcile_lock("synth-personal", owner="op", reason="cleanup", lock_dir=lock_dir, adb=None)
            self.assertEqual(ctx_ho.exception.code, WAIT_RESTORE)
            self.assertEqual(ctx_ho.exception.exit_code, 20)
            # Journal is retained in wait_restore and stale lease is NOT silently bypassed
            unresolved = list_unresolved_journals(lock_dir, "synth-personal")
            self.assertEqual(len(unresolved), 1)
            self.assertEqual(unresolved[0]["status"], "wait_restore")

            # Once reconnected with confirmed identity, reconcile recovers journal and clears quarantine
            adb.settings[("system", "screen_brightness")] = "44"
            rec = reconcile_lock(
                "synth-personal",
                owner="op",
                reason="reconnected and verified",
                lock_dir=lock_dir,
                adb=adb,
                pid_probe=lambda _p: False,
            )
            self.assertTrue(rec["reconciled"])
            self.assertEqual(rec["journal_summaries"][0]["restored_count"], 1)
            self.assertEqual(adb.settings[("system", "screen_brightness")], "120")
            self.assertFalse(list_unresolved_journals(lock_dir, "synth-personal"))

    def test_bench_brightness_integrates_single_journal_authority_and_preserves_owner_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            adb = MockSettingsAdb()

            # Standalone BrightnessGuard preserves owner edits
            with BrightnessGuard(adb, target_level=66):
                self.assertEqual(adb.settings[("system", "screen_brightness")], "66")
                adb.settings[("system", "screen_brightness")] = "201"  # owner edit!
            self.assertEqual(adb.settings[("system", "screen_brightness")], "201")
            self.assertEqual(adb.settings[("system", "screen_brightness_mode")], "1")

            # bench --brightness under non-session persistent lease refuses fail-closed (exit 3)
            acquire_lock("synth-personal", owner="b-owner", lock_dir=lock_dir, ttl_s=300)
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
                mock_adb_cls.return_value.resolve.return_value = adb
                rc_ref, out_ref, _ = _run_cli([
                    "bench", "--owner", "b-owner", "--lock-dir", str(lock_dir),
                    "--brightness", "80", "--no-preflight-faults", "--json", "--", "echo", "ok",
                ])
            self.assertEqual(rc_ref, 3)
            self.assertIn("session", out_ref.lower())
            release_lock("synth-personal", owner="b-owner", lock_dir=lock_dir)

            # bench --brightness standalone uses single-authority journal and preserves owner edit
            adb.settings[("system", "screen_brightness")] = "120"
            orig_shell = adb.shell

            def _edit_during_cmd(*args, timeout=15):
                if args[:1] == ("echo",):
                    adb.settings[("system", "screen_brightness")] = "199"  # owner edit mid-bench
                    return "ok\n"
                return orig_shell(*args, timeout=timeout)

            adb.shell = _edit_during_cmd
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
                mock_adb_cls.return_value.resolve.return_value = adb
                rc_ok, out_ok, _ = _run_cli([
                    "bench", "--lock-dir", str(lock_dir),
                    "--brightness", "75", "--no-preflight-faults", "--json", "--", "echo", "ok",
                ])
            self.assertEqual(rc_ok, 0, out_ok)
            self.assertEqual(adb.settings[("system", "screen_brightness")], "199")
            self.assertEqual(adb.settings[("system", "screen_brightness_mode")], "1")
            self.assertFalse(list_unresolved_journals(lock_dir, "synth-personal"))


class D9PersonalRoleAndRecoveryTests(unittest.TestCase):
    def test_default_role_is_personal_and_unknown_role_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty_pool = _write_pool(Path(tmp) / "empty.json", [])
            self.assertEqual(resolve_device_role(device_key="unlisted-phone", pool_config=empty_pool), "personal")

            bad_pool = _write_pool(Path(tmp) / "bad.json", [{"alias": "weird", "mode": "adb", "role": "experimental"}])
            with self.assertRaises(LockError) as ctx_role:
                resolve_device_role(device_key="weird", pool_config=bad_pool)
            self.assertEqual(ctx_role.exception.reason, "unknown_role")
            self.assertEqual(ctx_role.exception.exit_code, 3)

            with self.assertRaises(LockError) as ctx_rec:
                recover_device_journals("weird", lock_dir=Path(tmp) / "locks", role="experimental")
            self.assertEqual(ctx_rec.exception.reason, "unknown_role")

    def test_status_and_devices_surface_unresolved_journals_and_wait_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            adb = MockSettingsAdb()
            acquire_lock("synth-personal", owner="s1", lock_dir=lock_dir, session=True, adb=adb)
            set_brightness(adb, 33, owner="s1", lock_dir=lock_dir)

            # Force wait_restore by attempting release with no adb
            with self.assertRaises(OwnerHandoff):
                release_lock("synth-personal", owner="s1", lock_dir=lock_dir, adb=None)

            # lock status JSON + text
            rc_st, out_st, _ = _run_cli(["lock", "status", "--device-key", "synth-personal", "--lock-dir", str(lock_dir), "--json"])
            self.assertEqual(rc_st, 0)
            st = json.loads(out_st)
            self.assertTrue(st["unresolved_journal"])
            self.assertTrue(st["wait_restore"])
            self.assertEqual(st["handoff_code"], WAIT_RESTORE)
            self.assertEqual(len(st["unresolved_journals"]), 1)

            rc_txt, out_txt, _ = _run_cli(["lock", "status", "--device-key", "synth-personal", "--lock-dir", str(lock_dir)])
            self.assertEqual(rc_txt, 0)
            self.assertIn("WAIT_RESTORE", out_txt)

            # devices + devices --pool
            rec = DeviceRecord(
                model="Synth Test Phone",
                kind="physical",
                transport="usb",
                codename="synth-personal",
                product="synth-personal",
                tag="synth-personal",
                hardware_id="a1b2c3d4",
                lock_key="synth-personal",
                serial=SYNTH_SERIAL,
            )
            with mock.patch("phonelab.__main__.list_devices", return_value=[rec]):
                rc_d, out_d, _ = _run_cli(["devices", "--pool", "--lock-dir", str(lock_dir), "--json"])
            self.assertEqual(rc_d, 0)
            d_payload = json.loads(out_d)
            item = d_payload["devices"][0]
            self.assertTrue(item["unresolved_journal"])
            self.assertTrue(item["wait_restore"])
            self.assertEqual(item["handoff_code"], WAIT_RESTORE)
            self.assertNotIn(SYNTH_SERIAL, out_d)

            with mock.patch("phonelab.__main__.list_devices", return_value=[rec]):
                rc_dt, out_dt, _ = _run_cli(["devices", "--lock-dir", str(lock_dir)])
            self.assertEqual(rc_dt, 0)
            self.assertIn("WAIT_RESTORE", out_dt)

    def test_reboot_invalidates_transient_pid_and_revalidates_persistent_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            adb = MockSettingsAdb(boot_id="boot-1")
            acquire_lock("synth-personal", owner="rb-1", lock_dir=lock_dir, session=True, adb=adb)
            set_brightness(adb, 50, owner="rb-1", lock_dir=lock_dir)
            set_music_volume(adb, 2, owner="rb-1", lock_dir=lock_dir)
            set_wake(adb, True, owner="rb-1", lock_dir=lock_dir)
            record_owned_process("synth-personal", pid=7777, name="transient-proc", kind="device", owner="rb-1", lock_dir=lock_dir)

            # Device reboots; owner edited music_volume post-reboot; brightness stayed at 50
            adb.boot_id = "boot-2"
            adb.settings[("system", "volume_music_speaker")] = "11"  # owner edit
            adb.wakefulness = "Asleep"

            results = recover_device_journals("synth-personal", lock_dir=lock_dir, adb=adb)
            self.assertEqual(len(results), 1)
            res = results[0]
            self.assertTrue(res["rebooted"])
            self.assertEqual(res["restored_count"], 1)
            self.assertEqual(res["owner_edits_preserved"], 1)
            self.assertGreaterEqual(res["reboot_invalidated_count"], 2)  # PID + wake
            self.assertEqual(adb.killed_pids, [])  # MUST NOT kill recycled PID after reboot!
            self.assertEqual(adb.settings[("system", "screen_brightness")], "120")
            self.assertEqual(adb.settings[("system", "volume_music_speaker")], "11")  # preserved!

    def test_identity_mismatch_retains_journal_and_blocks_with_wait_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            adb = MockSettingsAdb(hardware_id="hw-original")
            acquire_lock("synth-personal", owner="id-1", lock_dir=lock_dir, session=True, adb=adb)
            set_brightness(adb, 40, owner="id-1", lock_dir=lock_dir)

            wrong_adb = MockSettingsAdb(hardware_id="hw-different")
            with self.assertRaises(OwnerHandoff) as ctx:
                recover_device_journals("synth-personal", lock_dir=lock_dir, adb=wrong_adb)
            self.assertEqual(ctx.exception.code, WAIT_RESTORE)
            self.assertEqual(ctx.exception.exit_code, 20)
            self.assertEqual(wrong_adb.settings[("system", "screen_brightness")], "120")  # untouched!
            self.assertTrue(list_unresolved_journals(lock_dir, "synth-personal"))

    def test_describe_registry_parity_with_session_and_exit_20(self):
        parser = build_parser(raise_on_error=True)
        self.assertEqual(verify_typed_spec_parity(parser), [])


class D10OwnerHandoffTests(unittest.TestCase):
    def test_all_six_wait_codes_emit_structured_exit_20_payloads(self):
        expected_codes = (
            WAIT_UNLOCK,
            WAIT_AUTH,
            WAIT_USB_REPLUG,
            WAIT_RSA,
            WAIT_SETUP_WIZARD,
            WAIT_RESTORE,
        )
        self.assertEqual(VALID_HANDOFF_CODES, expected_codes)
        for code in expected_codes:
            exc = OwnerHandoff(
                code,
                device=f"synth-dev ({SYNTH_SERIAL})",
                explanation=f"needs human for {code} on {SYNTH_SERIAL}",
                resume_instruction=f"phonelab lock status --device-key synth-dev",
                secrets=(SYNTH_SERIAL,),
            )
            self.assertEqual(exc.exit_code, 20)
            payload = exc.to_payload(command="lock release")
            self.assertEqual(payload["schema"], HANDOFF_SCHEMA)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["exit_code"], 20)
            self.assertEqual(payload["handoff_code"], code)
            self.assertFalse(payload["retryable"])
            self.assertTrue(payload["requires_human"])
            self.assertTrue(payload["resume_instruction"])
            self.assertEqual(payload["next_action"], payload["resume_instruction"])
            self.assertNotIn(SYNTH_SERIAL, json.dumps(payload))
            text = exc.format_text()
            self.assertIn(code, text)
            self.assertIn("exit 20", text)
            self.assertNotIn(SYNTH_SERIAL, text)

        with self.assertRaises(ValueError):
            OwnerHandoff("WAIT_BOGUS", device="synth-dev")

    def test_bounded_retry_cap_stops_after_at_most_one_attempt(self):
        calls = 0

        def _always_false() -> bool:
            nonlocal calls
            calls += 1
            return False

        with self.assertRaises(OwnerHandoff) as ctx:
            confirm_once_or_handoff(
                _always_false,
                code=WAIT_UNLOCK,
                device="synth-dev",
                max_attempts=99,  # MUST be capped at MAX_CONFIRMATION_ATTEMPTS (1)
            )
        self.assertEqual(calls, MAX_CONFIRMATION_ATTEMPTS)
        self.assertEqual(calls, 1)
        self.assertEqual(ctx.exception.attempts_used, 1)
        self.assertEqual(ctx.exception.exit_code, 20)

    def test_handoff_for_adb_state_mappings(self):
        self.assertEqual(handoff_for_adb_state("unauthorized", device="d").code, WAIT_RSA)
        self.assertEqual(handoff_for_adb_state("offline", device="d").code, WAIT_USB_REPLUG)
        self.assertEqual(handoff_for_adb_state("locked", device="d").code, WAIT_UNLOCK)
        self.assertEqual(handoff_for_adb_state("auth_required", device="d").code, WAIT_AUTH)
        self.assertEqual(handoff_for_adb_state("setup_wizard", device="d").code, WAIT_SETUP_WIZARD)
        self.assertEqual(handoff_for_adb_state("unknown_state", device="d").code, WAIT_RESTORE)


if __name__ == "__main__":
    unittest.main()
