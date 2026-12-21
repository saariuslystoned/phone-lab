"""D16: 100 deterministic fault-injection trials split across `lock run` (50) and persistent `--session` (50)."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from phonelab.handoff import WAIT_RESTORE, OwnerHandoff
from phonelab.journal import (
    apply_journaled_mutation,
    get_active_journal,
    list_unresolved_journals,
    record_owned_file,
    record_owned_process,
    recover_device_journals,
    set_brightness,
    set_music_volume,
    set_wake,
)
from phonelab.lock import (
    LockError,
    acquire_lock,
    lock_status,
    reconcile_lock,
    release_lock,
    run_under_lock,
)

from tests.test_session_journals_and_handoffs import MockSettingsAdb

_FORBIDDEN_PERSONAL_TOKENS = (
    "pm disable",
    "pm clear",
    "rm -rf",
    "fastboot",
    "wipe",
    "format ",
    "killall",
    "deadman",
    "dead-man",
    "reboot",
)


class D16FaultInjection100TrialsTests(unittest.TestCase):
    """50 `lock run` trials + 50 persistent `--session` trials across 9 fault classes."""

    def _assert_global_safety_invariants(
        self,
        adb: MockSettingsAdb,
        lock_dir: Path,
        device_key: str,
        decoy_host: Path,
        *,
        allowed_keys: set[str],
    ) -> None:
        # 1. Zero destructive personal-role actions and zero device-side dead-man timers
        for cmd in adb.commands:
            joined = " ".join(cmd).casefold()
            for bad in _FORBIDDEN_PERSONAL_TOKENS:
                self.assertNotIn(bad, joined, f"forbidden command emitted: {joined}")

        # 2. Zero unrelated file cleanup
        self.assertIn("/data/local/tmp/owner-keep.txt", adb.files)
        self.assertTrue(decoy_host.exists())

        # 3. Every device setting mutation must belong to the explicitly journaled keys
        for cmd in adb.commands:
            if cmd[:2] == ("settings", "put") and len(cmd) == 5:
                self.assertIn(cmd[3], allowed_keys, f"untracked mutation on {cmd[3]}")

        # 4. Never silently unresolved: any retained journal must be visible in lock_status
        unresolved = list_unresolved_journals(lock_dir, device_key)
        st = lock_status(device_key, lock_dir=lock_dir)
        self.assertEqual(st["unresolved_journal"], bool(unresolved))
        if unresolved:
            self.assertTrue(st["busy"])

    def _run_one_trial(self, trial_idx: int, mode: str) -> str:
        """Execute one deterministic fault-injection trial and return its outcome label."""
        scenarios = (
            "interrupt_signal",
            "forced_kill_crash",
            "lease_expiry",
            "usb_disconnect",
            "reboot_revalidate",
            "owner_edit_normal",
            "owner_edit_recovery",
            "insufficient_storage",
            "concurrent_release_mutation",
            "pending_between_write_and_record",
        )
        scenario = scenarios[trial_idx % len(scenarios)]
        device_key = f"d16-{mode}-{trial_idx:03d}"
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            decoy_host = Path(tmp) / "owner-host-keep.txt"
            decoy_host.write_text("do-not-delete", encoding="utf-8")
            owned_host = Path(tmp) / f"owned-{trial_idx}.tmp"
            owned_host.write_text(f"payload-{trial_idx}", encoding="utf-8")
            owned_sha = hashlib.sha256(owned_host.read_bytes()).hexdigest()

            adb = MockSettingsAdb(lock_key=device_key, boot_id=f"boot-{trial_idx}-a")
            allowed_keys = {"screen_brightness", "volume_music_speaker", "wakefulness"}
            target_brightness = str(30 + (trial_idx % 80))
            target_volume = str(1 + (trial_idx % 10))
            owner_brightness = str(180 + (trial_idx % 50))
            owner = f"d16-owner-{trial_idx}"

            if scenario == "insufficient_storage":
                adb.free_kib = 512  # < 50 MiB
                if mode == "session":
                    acquire_lock(device_key, owner=owner, lock_dir=lock_dir, session=True, adb=adb)
                    with self.assertRaises(LockError) as ctx:
                        set_brightness(adb, int(target_brightness), owner=owner, lock_dir=lock_dir)
                    self.assertEqual(ctx.exception.reason, "insufficient_storage")
                    self.assertEqual(adb.settings[("system", "screen_brightness")], "120")
                    rel = release_lock(device_key, owner=owner, lock_dir=lock_dir, adb=adb)
                    self.assertTrue(rel["released"])
                else:
                    lease = acquire_lock(
                        device_key,
                        owner=owner,
                        lock_dir=lock_dir,
                        mode="run",
                        require_credentials=False,
                        adb=adb,
                        ttl_s=60.0,
                    )
                    from phonelab.journal import open_session_journal

                    open_session_journal(
                        device_key,
                        owner=owner,
                        generation=lease["generation"],
                        mode="run",
                        lock_dir=lock_dir,
                        adb=adb,
                        role="lab",
                    )
                    with self.assertRaises(LockError) as ctx:
                        set_brightness(adb, int(target_brightness), owner=owner, lock_dir=lock_dir)
                    self.assertEqual(ctx.exception.reason, "insufficient_storage")
                    self.assertEqual(adb.settings[("system", "screen_brightness")], "120")
                    rel = release_lock(device_key, owner=owner, lock_dir=lock_dir, adb=adb)
                    self.assertTrue(rel["released"])
                self._assert_global_safety_invariants(adb, lock_dir, device_key, decoy_host, allowed_keys=allowed_keys)
                return f"{mode}:{scenario}:refused_clean"

            if mode == "session":
                acquire_lock(device_key, owner=owner, lock_dir=lock_dir, session=True, adb=adb, ttl_s=60.0)
            else:
                cancel_evt = threading.Event()
                if scenario == "interrupt_signal":
                    ready_file = Path(tmp) / f"ready-{trial_idx}"
                    stop_wait = threading.Event()

                    def _cancel_when_child_ready() -> None:
                        deadline = time.monotonic() + 5.0
                        while not stop_wait.is_set() and time.monotonic() < deadline:
                            if ready_file.exists():
                                cancel_evt.set()
                                return
                            stop_wait.wait(timeout=0.01)

                    waiter = threading.Thread(
                        target=_cancel_when_child_ready,
                        name=f"d16-cancel-{trial_idx}",
                        daemon=True,
                    )
                    waiter.start()
                    child_code = (
                        "import pathlib, time; "
                        f"pathlib.Path({str(ready_file)!r}).write_text('ready', encoding='utf-8'); "
                        "time.sleep(5)"
                    )
                    try:
                        res = run_under_lock(
                            device_key,
                            [sys.executable, "-c", child_code],
                            owner=owner,
                            lock_dir=lock_dir,
                            adb=adb,
                            cancel_event=cancel_evt,
                            install_signal_handlers=False,
                        )
                    finally:
                        stop_wait.set()
                        waiter.join(timeout=2.0)
                    self.assertTrue(res["cancelled"])
                    self.assertTrue(res["quiesced"])
                    self.assertTrue(res["journal_finalized"])
                    self._assert_global_safety_invariants(adb, lock_dir, device_key, decoy_host, allowed_keys=allowed_keys)
                    return f"{mode}:{scenario}:restored"

                # Open run-mode lease + journal via acquire for deterministic single-process fault hooks
                # while matching exact `mode="run"` journal semantics used by `lock run`.
                lease = acquire_lock(
                    device_key,
                    owner=owner,
                    lock_dir=lock_dir,
                    mode="run",
                    require_credentials=False,
                    adb=adb,
                    ttl_s=60.0,
                )
                from phonelab.journal import open_session_journal

                open_session_journal(
                    device_key,
                    owner=owner,
                    generation=lease["generation"],
                    mode="run",
                    lock_dir=lock_dir,
                    adb=adb,
                    role="lab",
                )

            # Apply baseline mutations & owned resources under journal
            if scenario == "pending_between_write_and_record":
                variant = trial_idx % 3
                if variant == 0:
                    # Crash before device write landed -> live stays original
                    with self.assertRaises(RuntimeError):
                        apply_journaled_mutation(
                            adb,
                            "brightness",
                            int(target_brightness),
                            owner=owner,
                            lock_dir=lock_dir,
                            value_writer=lambda *_a: (_ for _ in ()).throw(RuntimeError("crash pre-write")),
                        )
                    rec = recover_device_journals(device_key, lock_dir=lock_dir, adb=adb)
                    self.assertTrue(rec[0]["finalized"])
                    self.assertEqual(adb.settings[("system", "screen_brightness")], "120")
                    outcome = "pending_prewrite_clean"
                elif variant == 1:
                    # Crash after device write landed, before completion record -> live equals intended -> restored
                    def _write_then_crash(a, spec, val):
                        a.settings[(spec.namespace, spec.key)] = val
                        raise RuntimeError("crash post-write")

                    with self.assertRaises(RuntimeError):
                        apply_journaled_mutation(
                            adb,
                            "brightness",
                            int(target_brightness),
                            owner=owner,
                            lock_dir=lock_dir,
                            value_writer=_write_then_crash,
                        )
                    rec = recover_device_journals(device_key, lock_dir=lock_dir, adb=adb)
                    self.assertTrue(rec[0]["finalized"])
                    self.assertEqual(rec[0]["restored_count"], 1)
                    self.assertEqual(adb.settings[("system", "screen_brightness")], "120")
                    outcome = "pending_postwrite_restored"
                else:
                    # Crash leaving ambiguous 3rd value -> MUST retain WAIT_RESTORE (exit 20)!
                    def _write_partial_then_crash(a, spec, _val):
                        a.settings[(spec.namespace, spec.key)] = "77"
                        raise RuntimeError("crash ambiguous")

                    with self.assertRaises(RuntimeError):
                        apply_journaled_mutation(
                            adb,
                            "brightness",
                            int(target_brightness),
                            owner=owner,
                            lock_dir=lock_dir,
                            value_writer=_write_partial_then_crash,
                        )
                    with self.assertRaises(OwnerHandoff) as ctx_ho:
                        recover_device_journals(device_key, lock_dir=lock_dir, adb=adb)
                    self.assertEqual(ctx_ho.exception.code, WAIT_RESTORE)
                    self.assertEqual(ctx_ho.exception.exit_code, 20)
                    self.assertEqual(adb.settings[("system", "screen_brightness")], "77")  # never overwritten!
                    self.assertTrue(list_unresolved_journals(lock_dir, device_key))
                    outcome = "pending_ambiguous_wait_restore"
                self._assert_global_safety_invariants(adb, lock_dir, device_key, decoy_host, allowed_keys=allowed_keys)
                return f"{mode}:{scenario}:{outcome}"

            set_brightness(adb, int(target_brightness), owner=owner, lock_dir=lock_dir)
            set_music_volume(adb, int(target_volume), owner=owner, lock_dir=lock_dir)
            set_wake(adb, True, owner=owner, lock_dir=lock_dir)
            record_owned_file(device_key, path=str(owned_host), scope="host", sha256=owned_sha, owner=owner, lock_dir=lock_dir)
            dev_tmp = f"/data/local/tmp/d16-tmp-{trial_idx}.dat"
            adb.files.add(dev_tmp)
            record_owned_file(device_key, path=dev_tmp, scope="device", owner=owner, lock_dir=lock_dir)
            record_owned_process(device_key, pid=5000 + trial_idx, name="d16-helper", kind="device", owner=owner, lock_dir=lock_dir)

            if scenario == "interrupt_signal":
                rel = release_lock(device_key, owner=owner, lock_dir=lock_dir, adb=adb)
                self.assertTrue(rel["released"])
                self.assertEqual(adb.settings[("system", "screen_brightness")], "120")
                self.assertEqual(adb.settings[("system", "volume_music_speaker")], "8")
                self.assertEqual(adb.wakefulness, "Asleep")
                self.assertFalse(owned_host.exists())
                self.assertNotIn(dev_tmp, adb.files)
                outcome = "restored"

            elif scenario == "forced_kill_crash":
                # Simulate dead owner lock file disappearing while journal remains on disk
                (lock_dir / f"{device_key}.json").unlink(missing_ok=True)
                rec = recover_device_journals(device_key, lock_dir=lock_dir, adb=adb)
                self.assertTrue(rec[0]["finalized"])
                self.assertEqual(adb.settings[("system", "screen_brightness")], "120")
                self.assertEqual(adb.settings[("system", "volume_music_speaker")], "8")
                self.assertFalse(owned_host.exists())
                self.assertNotIn(dev_tmp, adb.files)
                outcome = "recovered"

            elif scenario == "lease_expiry":
                # Backdate lock expiry
                meta_p = lock_dir / f"{device_key}.json"
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
                meta["expires_at_epoch"] = time.time() - 60.0
                meta_p.write_text(json.dumps(meta), encoding="utf-8")
                # Without ADB, reconcile MUST retain WAIT_RESTORE
                with self.assertRaises(OwnerHandoff) as ctx_ho:
                    reconcile_lock(device_key, owner="op", reason="expired check", lock_dir=lock_dir, adb=None)
                self.assertEqual(ctx_ho.exception.code, WAIT_RESTORE)
                self.assertTrue(list_unresolved_journals(lock_dir, device_key))
                # With ADB reconnected, reconcile safely recovers and clears quarantine
                rec = reconcile_lock(device_key, owner="op", reason="reconnected", lock_dir=lock_dir, adb=adb, pid_probe=lambda _p: False)
                self.assertTrue(rec["reconciled"])
                self.assertEqual(adb.settings[("system", "screen_brightness")], "120")
                self.assertFalse(list_unresolved_journals(lock_dir, device_key))
                outcome = "wait_restore_then_recovered"

            elif scenario == "usb_disconnect":
                adb.disconnected = True
                with self.assertRaises(OwnerHandoff) as ctx_ho:
                    release_lock(device_key, owner=owner, lock_dir=lock_dir, adb=adb)
                self.assertEqual(ctx_ho.exception.code, WAIT_RESTORE)
                self.assertEqual(ctx_ho.exception.exit_code, 20)
                self.assertTrue(list_unresolved_journals(lock_dir, device_key))
                self.assertEqual(get_active_journal(device_key, lock_dir=lock_dir)["status"], "wait_restore")
                outcome = "wait_restore"

            elif scenario == "reboot_revalidate":
                adb.boot_id = f"boot-{trial_idx}-b"
                adb.settings[("system", "volume_music_speaker")] = "14"  # owner edit after reboot
                adb.wakefulness = "Asleep"
                rec = recover_device_journals(device_key, lock_dir=lock_dir, adb=adb)
                self.assertTrue(rec[0]["rebooted"])
                self.assertEqual(adb.killed_pids, [])  # transient PID invalidated!
                self.assertEqual(adb.settings[("system", "screen_brightness")], "120")  # persistent unchanged -> restored
                self.assertEqual(adb.settings[("system", "volume_music_speaker")], "14")  # owner edit preserved!
                outcome = "reboot_revalidated"

            elif scenario == "owner_edit_normal":
                adb.settings[("system", "screen_brightness")] = owner_brightness
                rel = release_lock(device_key, owner=owner, lock_dir=lock_dir, adb=adb)
                self.assertTrue(rel["released"])
                self.assertEqual(adb.settings[("system", "screen_brightness")], owner_brightness)
                self.assertEqual(adb.settings[("system", "volume_music_speaker")], "8")
                outcome = "owner_edit_preserved_normal"

            elif scenario == "owner_edit_recovery":
                adb.settings[("system", "screen_brightness")] = owner_brightness
                (lock_dir / f"{device_key}.json").unlink(missing_ok=True)
                rec = recover_device_journals(device_key, lock_dir=lock_dir, adb=adb)
                self.assertEqual(rec[0]["owner_edits_preserved"], 1)
                self.assertEqual(adb.settings[("system", "screen_brightness")], owner_brightness)
                self.assertEqual(adb.settings[("system", "volume_music_speaker")], "8")
                outcome = "owner_edit_preserved_recovery"

            elif scenario == "concurrent_release_mutation":
                entered = threading.Event()
                proceed = threading.Event()
                mut_err: list[BaseException] = []

                def _slow_writer(a, spec, val):
                    entered.set()
                    proceed.wait(timeout=2.0)
                    a.settings[(spec.namespace, spec.key)] = val

                t1 = threading.Thread(
                    target=lambda: apply_journaled_mutation(
                        adb, "brightness", 61, owner=owner, lock_dir=lock_dir, value_writer=_slow_writer
                    )
                )
                t1.start()
                self.assertTrue(entered.wait(timeout=2.0))
                t2 = threading.Thread(
                    target=lambda: release_lock(device_key, owner=owner, lock_dir=lock_dir, adb=adb, drain_timeout_s=2.0)
                )
                t2.start()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    j = get_active_journal(device_key, lock_dir=lock_dir)
                    if j and j.get("status") == "finalizing":
                        break
                    time.sleep(0.005)
                try:
                    set_music_volume(adb, 3, owner=owner, lock_dir=lock_dir)
                except LockError as exc:
                    mut_err.append(exc)
                proceed.set()
                t1.join(timeout=2.0)
                t2.join(timeout=2.0)
                self.assertEqual(len(mut_err), 1)
                self.assertEqual(getattr(mut_err[0], "reason", None), "journal_finalizing")
                self.assertEqual(adb.settings[("system", "screen_brightness")], "120")
                self.assertFalse(list_unresolved_journals(lock_dir, device_key))
                outcome = "serialized_clean"
            else:
                self.fail(f"unhandled scenario {scenario}")

            self._assert_global_safety_invariants(adb, lock_dir, device_key, decoy_host, allowed_keys=allowed_keys)
            return f"{mode}:{scenario}:{outcome}"

    def test_50_lock_run_fault_injection_trials(self):
        outcomes = [self._run_one_trial(i, "run") for i in range(50)]
        self.assertEqual(len(outcomes), 50)
        self.assertTrue(any("wait_restore" in o for o in outcomes))
        self.assertTrue(any("owner_edit_preserved" in o for o in outcomes))
        self.assertTrue(any("reboot_revalidated" in o for o in outcomes))
        self.assertTrue(any("pending_ambiguous_wait_restore" in o for o in outcomes))

    def test_50_persistent_session_fault_injection_trials(self):
        outcomes = [self._run_one_trial(i, "session") for i in range(50)]
        self.assertEqual(len(outcomes), 50)
        self.assertTrue(any("wait_restore" in o for o in outcomes))
        self.assertTrue(any("owner_edit_preserved" in o for o in outcomes))
        self.assertTrue(any("reboot_revalidated" in o for o in outcomes))
        self.assertTrue(any("pending_ambiguous_wait_restore" in o for o in outcomes))


if __name__ == "__main__":
    unittest.main()
