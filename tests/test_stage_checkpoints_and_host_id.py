"""Stable host identity, durable stage checkpoints, bounded reconnects, and the host-stall cutoff.

Workflow runs drive a fake adb script; no device is contacted.
"""
from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from phonelab import journal, lock, vitals
from phonelab.adb import Adb, AdbError
from phonelab.handoff import WAIT_UNLOCK, WAIT_USB_REPLUG, OwnerHandoff
from phonelab.journal import (
    StageCheckpoint,
    attach_stage_checkpoint,
    finalize_journal,
    get_active_journal,
    journal_stage_checkpoints,
    list_unresolved_journals,
    load_stage_checkpoint,
    load_stage_checkpoints,
    open_session_journal,
    sha256_file,
    validate_checkpoint_for_resume,
    write_stage_checkpoint,
)
from phonelab.lock import (
    LockError,
    acquire_lock,
    check_authority_host,
    lock_status,
    reconcile_lock,
    release_lock,
    renew_lock,
    run_under_lock,
)
from phonelab.vitals import (
    THERMAL_WORKFLOW_SCHEMA,
    ThermalWorkflowSpec,
    WorkflowOperation,
    run_thermal_workflow,
)

SERIAL = "SYNTH_TEST_CHECKPOINT_01"
KEY = "synth-checkpoint"
OWNER = "checkpoint-agent"
THIS_MACHINE, OTHER_MACHINE = "a" * 32, "b" * 32
DIGEST_A, DIGEST_B = "1" * 64, "2" * 64

FAKE_ADB = """\
#!/bin/sh
state=$FAKE_DEVICE_STATE
[ "$1" = "-s" ] || exit 64
shift 2
[ -f "$state/unplugged" ] && { echo "adb: device not found" >&2; exit 1; }
[ "$1" = get-state ] && { echo device; exit 0; }
[ "$1" = shell ] || exit 64
shift
case "$*" in
  "dumpsys thermalservice")
    echo "Current temperatures from HAL:"
    echo "  Temperature{mValue=$(cat "$state/temp"), mType=0, mName=CPU, mStatus=0}" ;;
  "dumpsys window policy")
    echo "    KeyguardServiceDelegate"; echo "      showing=$(cat "$state/locked" 2>/dev/null || echo false)" ;;
  "settings get system screen_off_timeout") echo 60000 ;;
  "cat /proc/sys/kernel/random/boot_id") echo boot-1 ;;
  "broken") exit 1 ;;
  *) exit 0 ;;
esac
"""


class TempCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.locks = self.root / "locks"
        self.start(mock.patch.dict(os.environ))
        for name in [n for n in os.environ if n.startswith("PHONELAB_") or n == "ANDROID_SERIAL"]:
            del os.environ[name]

    def start(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def refused(self, reason: str, call, *args, **kwargs) -> LockError:
        with self.assertRaises(LockError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.reason, reason, caught.exception)
        return caught.exception


class HostIdentityTests(TempCase):
    def setUp(self) -> None:
        super().setUp()
        self.be("Mac.localdomain")
        self.aliases = self.start(mock.patch.object(lock, "_macos_host_aliases", return_value=[]))
        self.start(mock.patch.object(lock, "detect_mount_fs_type", lambda _path: self.fs_type))
        self.fs_type: str | None = "apfs"

    def be(self, hostname: str, fingerprint: str | None = THIS_MACHINE) -> None:
        """Pretend that later calls run on this host."""
        for patcher in (
            mock.patch.object(socket, "gethostname", return_value=hostname),
            mock.patch.object(lock, "_local_host_fingerprint", return_value=fingerprint),
        ):
            self.start(patcher)

    def acquire(self, **kwargs) -> dict:
        return acquire_lock(KEY, owner=OWNER, lock_dir=self.locks, **kwargs)

    def renew(self, **kwargs) -> dict:
        return renew_lock(KEY, owner=OWNER, lock_dir=self.locks, **kwargs)

    def release(self) -> dict:
        return release_lock(KEY, owner=OWNER, lock_dir=self.locks)

    def test_declared_host_is_used_everywhere(self) -> None:
        os.environ["PHONELAB_HOST"] = "lab-bench"
        self.assertEqual(lock._local_host_id(), "lab-bench")
        lease = self.acquire(session=True)
        self.assertEqual((lease["host"], lease["authority_host"]), ("lab-bench", "lab-bench"))
        self.assertEqual(get_active_journal(KEY, lock_dir=self.locks)["authority_host"], "lab-bench")
        self.be("renamed.example", None)
        self.assertEqual(self.renew()["authority_host"], "lab-bench")
        self.assertFalse(lock_status(KEY, lock_dir=self.locks)["authority_conflict"])
        self.assertTrue(self.release()["released"])

    def test_generic_declared_host_does_not_become_an_identity(self) -> None:
        for name in ("local", "localhost", "127.0.0.1", " "):
            os.environ["PHONELAB_HOST"] = name
            self.assertEqual(lock._local_host_id(), "Mac.localdomain")

    def test_renamed_host_renews_and_releases_its_own_session(self) -> None:
        for renamed in ("Mac.local", "Mac.lan", "mac", "workstation.local", "dhcp-17.corp.example"):
            with self.subTest(renamed):
                self.be("Mac.localdomain")
                lease = self.acquire(session=True)
                self.assertEqual(lease["host_fingerprint"], THIS_MACHINE)
                self.be(renamed)
                self.assertFalse(lock_status(KEY, lock_dir=self.locks)["authority_conflict"])
                self.assertEqual(self.renew()["host_fingerprint"], THIS_MACHINE)
                self.assertEqual(self.acquire(session=True)["host_fingerprint"], THIS_MACHINE)
                self.assertTrue(self.release()["released"])
                self.assertEqual(list_unresolved_journals(self.locks, KEY), [])

    def test_suffix_change_needs_no_fingerprint_but_a_new_name_does(self) -> None:
        self.be("Mac.localdomain", None)
        self.assertNotIn("host_fingerprint", self.acquire())
        self.be("Mac.home.arpa", None)
        self.renew()
        self.be("workstation.local", None)
        self.refused("authority_conflict", self.renew)
        self.aliases.return_value = ["Mac"]
        self.renew()

    def test_another_machine_is_refused_even_with_the_same_name(self) -> None:
        self.acquire(session=True)
        for hostname in ("workstation.local", "Mac.local", "Mac.localdomain"):
            with self.subTest(hostname):
                self.be(hostname, OTHER_MACHINE)
                self.refused("authority_conflict", self.renew)
                self.refused("authority_conflict", self.acquire)
                self.refused("authority_conflict", self.release)
                self.assertTrue(lock_status(KEY, lock_dir=self.locks)["authority_conflict"])

    def test_fingerprint_never_overrides_an_explicit_host(self) -> None:
        record = self.acquire()
        self.refused(
            "authority_conflict",
            check_authority_host,
            existing_lock=record,
            local_host="remote-box",
            lock_root=self.locks,
        )
        self.refused("authority_conflict", self.renew, pool_host="remote-box")
        self.refused("authority_conflict", check_authority_host, pool_host="Mac.lan", local_host="Mac.local")
        for pool_host in ("Mac.lan", "mac", "local"):
            check_authority_host(pool_host=pool_host)
        for pool_host in ("Mac.corp.example", "Mac2.localdomain", ".local"):
            self.refused("authority_conflict", check_authority_host, pool_host=pool_host)

    def test_fingerprint_needs_a_local_lock_root(self) -> None:
        record = self.acquire()
        self.be("workstation.local")
        self.refused("authority_conflict", check_authority_host, existing_lock=record)
        for fs_type in ("nfs", "smbfs", None):
            self.fs_type = fs_type
            self.refused("authority_conflict", check_authority_host, existing_lock=record, lock_root=self.locks)
        self.fs_type = "ext4"
        check_authority_host(existing_lock=record, lock_root=self.locks)

    def test_a_lock_for_another_host_never_gets_this_fingerprint(self) -> None:
        record = self.acquire(host="remote-box", authority_host="remote-box")
        self.assertNotIn("host_fingerprint", record)
        self.refused("authority_conflict", self.renew)
        opened = open_session_journal(
            KEY, owner=OWNER, generation=1, lock_dir=self.root / "other", authority_host="remote-box"
        )
        self.assertNotIn("host_fingerprint", opened)
        self.refused("authority_conflict", finalize_journal, KEY, lock_dir=self.root / "other")

    def test_dead_holder_is_still_found_after_a_rename(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", ""])
        child.wait()
        self.acquire(pid=child.pid)
        self.be("workstation.local", OTHER_MACHINE)
        self.assertFalse(lock_status(KEY, lock_dir=self.locks)["quarantined"], "a foreign PID proves nothing")
        self.be("workstation.local")
        self.assertEqual(lock_status(KEY, lock_dir=self.locks)["quarantine_reason"], "dead_holder_pid")

    def test_lock_run_records_the_fingerprint(self) -> None:
        code = "import json,sys;sys.exit(json.load(open(sys.argv[1]))['host_fingerprint']!=sys.argv[2])"
        argv = [sys.executable, "-c", code, str(self.locks / f"{KEY}.json"), THIS_MACHINE]
        self.assertEqual(run_under_lock(KEY, argv, owner=OWNER, lock_dir=self.locks)["exit_code"], 0)


class FingerprintSourceTests(TempCase):
    def test_fingerprint_is_stable_and_hides_the_machine_id(self) -> None:
        machine_id = "d" * 32
        with mock.patch.object(lock, "_read_machine_id", return_value=machine_id):
            first = lock._local_host_fingerprint()
            with mock.patch.object(socket, "gethostname", return_value="renamed"):
                self.assertEqual(lock._local_host_fingerprint(), first)
        self.assertRegex(first, r"^[0-9a-f]{32}$")
        self.assertNotIn(machine_id[:8], first)
        with mock.patch.object(lock, "_read_machine_id", return_value=None):
            self.assertIsNone(lock._local_host_fingerprint())

    def test_linux_machine_id_is_ignored_in_containers_and_when_unset(self) -> None:
        path = self.root / "machine-id"
        self.start(mock.patch.object(lock.sys, "platform", "linux"))
        self.start(mock.patch.object(lock, "_MACHINE_ID_PATHS", (str(self.root / "missing"), str(path))))
        namespace = self.start(mock.patch.object(lock.os, "readlink", return_value="pid:[4026531836]"))
        path.write_text("c" * 32 + "\n", encoding="ascii")
        self.assertEqual(lock._read_machine_id(), "c" * 32)
        for unset in ("uninitialized\n", "0" * 32, ""):
            path.write_text(unset, encoding="ascii")
            self.assertIsNone(lock._read_machine_id())
        path.write_text("c" * 32, encoding="ascii")
        namespace.return_value = "pid:[4026532001]"
        self.assertIsNone(lock._read_machine_id())


def checkpoint(index: int = 1, **changes) -> StageCheckpoint:
    base = StageCheckpoint(
        run_id="tw-1",
        stage_id=f"stage-{index:02d}",
        stage_index=index,
        status="completed",
        protocol_digest=DIGEST_A,
        completed_at_utc="2026-01-01T00:00:00Z",
    )
    return replace(base, **changes)


class CheckpointFileTests(TempCase):
    def setUp(self) -> None:
        super().setUp()
        self.path = self.root / "private" / "checkpoints.json"

    def test_round_trip_is_private_and_keeps_other_stages(self) -> None:
        self.assertEqual(load_stage_checkpoints(self.path), [])
        self.assertIsNone(load_stage_checkpoint(self.path))
        first = checkpoint(artifact_sha256={"app": DIGEST_B}, block_position=("ABBA", 2), revalidated=True)
        unfinished = checkpoint(2, status="interrupted", completed_at_utc=None, interruption_reason="host_stall")
        for item in (first, unfinished, checkpoint(2)):
            write_stage_checkpoint(self.path, item)
        self.assertEqual(load_stage_checkpoints(self.path), [first, checkpoint(2)])
        self.assertEqual(load_stage_checkpoint(self.path).stage_index, 2)
        self.assertEqual(load_stage_checkpoint(self.path, stage_index=1).block_position, ["ABBA", 2])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], [self.path.name], "no temporary file is left")

    def test_another_run_cannot_be_mixed_in(self) -> None:
        write_stage_checkpoint(self.path, checkpoint())
        before = self.path.read_bytes()
        for other in (checkpoint(2, run_id="tw-2"), checkpoint(2, protocol_digest=DIGEST_B)):
            self.refused("checkpoint_mismatch", write_stage_checkpoint, self.path, other)
        self.assertEqual(self.path.read_bytes(), before)

    def test_damaged_files_are_refused(self) -> None:
        write_stage_checkpoint(self.path, checkpoint(status="interrupted", completed_at_utc=None))
        good = self.path.read_text(encoding="utf-8")
        bad = {
            "empty": "",
            "truncated": good[:-20],
            "not an object": "[]",
            "duplicate key": good.replace('"run_id"', '"run_id": "tw-1",\n "run_id"', 1),
            "duplicate top key": good.replace('"schema"', '"checkpoints": [],\n "schema"', 1),
            "edited value": good.replace('"revalidated": false', '"revalidated": true'),
            "extra field": good.replace("{", '{"extra": 1,', 1),
            "deeply nested": "[" * 100_000,
        }
        for name, text in bad.items():
            with self.subTest(name):
                self.assertNotEqual(text, good)
                self.path.write_text(text, encoding="utf-8")
                self.refused("checkpoint_corrupt", load_stage_checkpoints, self.path)
                self.refused("checkpoint_corrupt", write_stage_checkpoint, self.path, checkpoint())
                self.assertEqual(self.path.read_text(encoding="utf-8"), text, "the evidence is kept")

    def test_shared_linked_and_special_files_are_refused(self) -> None:
        write_stage_checkpoint(self.path, checkpoint())
        link = self.path.with_name("link.json")
        link.symlink_to(self.path)
        fifo = self.path.with_name("fifo")
        os.mkfifo(fifo, 0o600)
        for path in (link, fifo, self.path.parent):
            self.refused("checkpoint_corrupt", load_stage_checkpoints, path)
        self.path.chmod(0o644)
        self.refused("checkpoint_corrupt", load_stage_checkpoints, self.path)

    def test_malformed_values_are_refused_without_being_repeated(self) -> None:
        marker = "secret-marker!"
        bad = [
            {"run_id": marker},
            {"stage_id": ""},
            {"stage_index": 0},
            {"stage_index": True},
            {"status": marker},
            {"protocol_digest": marker},
            {"artifact_sha256": {"app": marker}},
            {"artifact_sha256": marker},
            {"block_position": {marker: {1}}},
            {"block_position": float("nan")},
            {"completed_at_utc": None},
            {"completed_at_utc": "2026-01-01T00:00:00"},
            {"interruption_reason": marker},
            {"status": "failed"},
            {"revalidated": 1},
        ]
        for changes in bad:
            with self.subTest(changes), self.assertRaises(ValueError) as caught:
                checkpoint(**changes)
            self.assertNotIn(marker, str(caught.exception))

    def test_validation_fails_closed(self) -> None:
        artifact = self.root / "app.bin"
        artifact.write_bytes(b"build one")
        digests = {"app": sha256_file(artifact)}
        done = checkpoint(artifact_sha256=digests, block_position={"block": 1, "slot": 2})
        good = {
            "protocol_digest": DIGEST_A,
            "stage_id": "stage-01",
            "stage_index": 1,
            "artifact_sha256": digests,
            "block_position": {"slot": 2, "block": 1},
            "artifact_paths": {"app": artifact},
        }
        self.assertTrue(validate_checkpoint_for_resume(done, **good))
        self.assertTrue(validate_checkpoint_for_resume(done.to_record(), **good))
        for status in ("interrupted", "failed"):
            unfinished = replace(done, status=status, completed_at_utc=None)
            self.assertFalse(validate_checkpoint_for_resume(unfinished, **good))
        for changes in (
            {"protocol_digest": DIGEST_B},
            {"stage_id": "stage-02"},
            {"stage_index": 2},
            {"artifact_sha256": {"app": DIGEST_B}},
            {"artifact_sha256": None},
            {"block_position": {"block": 1, "slot": 3}},
            {"block_position": None},
            {"artifact_paths": {"app": self.root / "missing"}},
            {"artifact_paths": {"unrecorded": artifact}},
        ):
            with self.subTest(changes):
                self.refused("checkpoint_mismatch", validate_checkpoint_for_resume, done, **{**good, **changes})
        artifact.write_bytes(b"build two")
        self.refused("checkpoint_mismatch", validate_checkpoint_for_resume, done, **good)
        self.refused("checkpoint_corrupt", validate_checkpoint_for_resume, {"schema": "x"}, **good)

    def test_a_single_digest_can_be_checked_on_disk(self) -> None:
        artifact = self.root / "app.bin"
        artifact.write_bytes(b"build one")
        digest = sha256_file(artifact)
        done = checkpoint(artifact_sha256=digest)
        call = {"protocol_digest": DIGEST_A, "artifact_sha256": digest, "artifact_paths": {"any": artifact}}
        self.assertTrue(validate_checkpoint_for_resume(done, **call))
        artifact.unlink()
        self.refused("checkpoint_mismatch", validate_checkpoint_for_resume, done, **call)


class JournalCheckpointTests(TempCase):
    def test_attached_checkpoints_round_trip_and_old_journals_still_work(self) -> None:
        lease = acquire_lock(KEY, owner=OWNER, lock_dir=self.locks, session=True)
        credentials = {
            "owner": OWNER,
            "token": lease["lease_token"],
            "generation": lease["generation"],
            "journal_id": lease["session_journal_id"],
            "lock_dir": self.locks,
        }
        before = get_active_journal(KEY, lock_dir=self.locks)
        self.assertNotIn("checkpoints", before)
        self.assertEqual(journal_stage_checkpoints(before), [])

        unfinished = checkpoint(2, status="interrupted", completed_at_utc=None)
        for item in (checkpoint(), unfinished, checkpoint(2)):
            attach_stage_checkpoint(KEY, item, **credentials)
        after = get_active_journal(KEY, lock_dir=self.locks)
        self.assertEqual(journal_stage_checkpoints(after), [checkpoint(), checkpoint(2)])
        self.assertEqual({k: after[k] for k in before if not k.startswith("updated")},
                         {k: before[k] for k in before if not k.startswith("updated")})

        self.refused("checkpoint_corrupt", journal_stage_checkpoints, {"checkpoints": [{"stage_index": 1}]})
        with self.assertRaises(LockError):
            attach_stage_checkpoint(KEY, checkpoint(3), **{**credentials, "token": "wrong"})
        self.assertTrue(release_lock(KEY, owner=OWNER, lock_dir=self.locks)["released"])


class WorkflowCase(TempCase):
    def setUp(self) -> None:
        super().setUp()
        self.state, self.out = self.root / "state", self.root / "out"
        self.state.mkdir()
        self.checkpoints = self.root / "checkpoints.json"
        script = self.root / "adb"
        script.write_text(FAKE_ADB, encoding="utf-8")
        script.chmod(0o700)
        self.adb = Adb(serial=SERIAL, adb=str(script))
        self.adb.lock_key = self.adb.tag = KEY
        self.adb.hardware_id = "a1b2c3d4"
        pool = self.root / "pool.json"
        entry = {"alias": KEY, "mode": "adb", "codename": KEY, "role": "lab", "serial": SERIAL}
        pool.write_text(json.dumps({"host": "local", "devices": [entry]}), encoding="utf-8")
        os.environ.update(PHONELAB_POOL_CONFIG=str(pool), FAKE_DEVICE_STATE=str(self.state))
        (self.state / "temp").write_text("30.0", encoding="utf-8")
        self.ran: list[str] = []
        self.behaviour: dict[str, list] = {"one": [], "two": []}
        operations = {
            **vitals.WORKFLOW_OPERATIONS,
            **{
                f"test.{name}": WorkflowOperation(self._operation(name), frozenset({"lab"}), 60.0, writes_output=True)
                for name in self.behaviour
            },
        }
        self.start(mock.patch.object(vitals, "WORKFLOW_OPERATIONS", operations))

    def _operation(self, name: str):
        """A stage that writes one file. Each queued behaviour runs once, instead of finishing normally."""

        def _run(ctx):
            self.ran.append(name)
            ctx.out_dir.mkdir(parents=True, exist_ok=True)
            with (ctx.out_dir / "timeline.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(f"{name} {len(self.ran)}\n")
            if self.behaviour[name]:
                self.behaviour[name].pop(0)(ctx)
            return {"stage": name}

        return _run

    def unplug(self, ctx=None) -> None:
        (self.state / "unplugged").touch()
        if ctx is not None:
            ctx.adb.shell("true")

    def replug(self) -> bool:
        (self.state / "unplugged").unlink(missing_ok=True)
        return True

    def spec(self, **changes) -> ThermalWorkflowSpec:
        return ThermalWorkflowSpec.from_spec(
            {
                "schema": THERMAL_WORKFLOW_SCHEMA,
                "sensor": "max_soc_c",
                "start_below_c": 39.0,
                "abort_at_or_above_c": 41.0,
                "sample_interval_ms": 50,
                "max_sample_age_ms": 10_000,
                "cooldown_timeout_s": 0,
                "pre_checks": [],
                "post_checks": [],
                "stages": [{"op": "test.one", "deadline_s": 30}, {"op": "test.two", "deadline_s": 30}],
                **changes,
            }
        )

    def run_flow(self, spec: ThermalWorkflowSpec | None = None, **kwargs) -> dict:
        options = {"checkpoint_path": self.checkpoints, "out_dir": self.out, **kwargs}
        return run_thermal_workflow(self.adb, spec or self.spec(), owner=OWNER, lock_dir=self.locks, **options)

    def assert_released(self) -> None:
        self.assertFalse(lock_status(KEY, lock_dir=self.locks)["busy"])

    def assert_stages(self, result: dict, verdict: str, *statuses: str) -> None:
        self.assertEqual((result["verdict"], result["status"]), (verdict, verdict), result)
        self.assertEqual([s["status"] for s in result["stages"]], list(statuses), result)


class ResumeTests(WorkflowCase):
    def interrupt_stage_two(self, **kwargs) -> dict:
        self.behaviour["two"].append(self.unplug)
        result = self.run_flow(**kwargs)
        self.assertEqual(result["verdict"], "interrupted_transport", result)
        self.assertEqual(result["completed_stages"], [1])
        self.replug()
        return result

    def test_resumes_after_a_transport_drop_without_repeating_stage_one(self) -> None:
        first = self.interrupt_stage_two()
        self.assertEqual((first["exit_code"], first["resumed_from_checkpoint"]), (4, False))
        self.assertEqual(stat.S_IMODE(self.checkpoints.stat().st_mode), 0o600)
        one, two = load_stage_checkpoints(self.checkpoints)
        self.assertEqual((one.status, two.status), ("completed", "interrupted"))
        self.assertEqual((one.run_id, two.interruption_reason), (first["run_id"], "interrupted_transport"))
        self.assertNotIn(SERIAL, self.checkpoints.read_text(encoding="utf-8"))
        self.assert_released()

        second = self.run_flow()
        self.assert_stages(second, "completed", "checkpointed", "completed")
        self.assertEqual(self.ran, ["one", "two", "two"])
        self.assertTrue(second["ok"] and second["resumed_from_checkpoint"])
        self.assertEqual((second["skipped_stages"], second["completed_stages"]), ([1], [1, 2]))
        self.assertEqual(second["run_id"], first["run_id"])
        # The second attempt has its own directory, so the two timelines are not mixed.
        self.assertEqual((self.out / "stage-02" / "timeline.jsonl").read_text(encoding="utf-8"), "two 2\n")
        self.assertEqual((self.out / "stage-02-attempt-2" / "timeline.jsonl").read_text(encoding="utf-8"), "two 3\n")

        third = self.run_flow()
        self.assert_stages(third, "completed", "checkpointed", "checkpointed")
        self.assertEqual(len(self.ran), 3)
        self.assert_released()

    def test_resumes_after_an_owner_handoff(self) -> None:
        def _locked(_ctx):
            raise OwnerHandoff(WAIT_UNLOCK, device=KEY)

        self.behaviour["two"].append(_locked)
        first = self.run_flow()
        self.assertEqual((first["exit_code"], first["handoff"]["handoff_code"]), (20, WAIT_UNLOCK), first)
        latest = load_stage_checkpoint(self.checkpoints)
        self.assertEqual((latest.status, latest.interruption_reason), ("interrupted", "owner_handoff:WAIT_UNLOCK"))
        self.assert_stages(self.run_flow(), "completed", "checkpointed", "completed")
        self.assertEqual(self.ran, ["one", "two", "two"])

    def test_resumes_after_a_retained_lease_is_reconciled(self) -> None:
        spec = self.spec(post_checks=[{"category": "settings", "target": "system/screen_off_timeout"}])
        first = self.interrupt_stage_two(spec=spec)
        self.assertEqual((first["exit_code"], first["teardown"]), (20, "wait_restore"))
        retained = get_active_journal(KEY, lock_dir=self.locks)
        self.assertEqual([c.status for c in journal_stage_checkpoints(retained)], ["completed", "interrupted"])
        self.assertEqual(retained["workflow_verdict"], "interrupted_transport")
        with mock.patch.object(lock.time, "time", return_value=lock.time.time() + 3600):
            reconcile_lock(KEY, owner=OWNER, reason="replugged", lock_dir=self.locks, adb=self.adb)
        self.assert_stages(self.run_flow(spec), "completed", "checkpointed", "completed")
        self.assertEqual(self.ran, ["one", "two", "two"])

    def test_a_changed_run_is_refused_before_the_lease(self) -> None:
        bound = {"artifact_digests": {"driver": DIGEST_A}, "block_position": {"block": 1, "slot": "A1"}}
        self.interrupt_stage_two(**bound)
        saved = self.checkpoints.read_bytes()
        stages = [{"op": "test.one", "deadline_s": 30}, {"op": "test.two", "deadline_s": 31}]
        cases = {
            "limit": {**bound, "spec": self.spec(abort_at_or_above_c=41.5)},
            "stage": {**bound, "spec": self.spec(stages=stages)},
            "artifact": {**bound, "artifact_digests": {"driver": DIGEST_B}},
            "no artifacts": {**bound, "artifact_digests": None},
            "position": {**bound, "block_position": {"block": 1, "slot": "B1"}},
        }
        with mock.patch.object(lock, "acquire_lock", side_effect=AssertionError("must refuse before the lease")):
            for name, kwargs in cases.items():
                with self.subTest(name):
                    refusal = self.refused("checkpoint_mismatch", self.run_flow, **kwargs)
                    self.assertEqual((refusal.exit_code, refusal.retryable), (3, False))
            with self.subTest("another device of the same model"):
                with mock.patch.object(self.adb, "hardware_id", "ffffffff"):
                    self.refused("checkpoint_mismatch", self.run_flow, **bound)
            with self.subTest("output"):
                output = self.out / "stage-01" / "timeline.jsonl"
                original = output.read_text(encoding="utf-8")
                output.write_text("changed", encoding="utf-8")
                self.refused("checkpoint_mismatch", self.run_flow, **bound)
                output.unlink()
                self.refused("checkpoint_mismatch", self.run_flow, **bound)
                output.write_text(original, encoding="utf-8")
        self.assertEqual((self.ran, self.checkpoints.read_bytes()), (["one", "two"], saved))
        self.assertEqual(self.run_flow(**bound)["verdict"], "completed")

    def test_corrupt_file_is_refused_before_the_lease(self) -> None:
        self.checkpoints.write_text('{"schema": 1, "schema": 2}', encoding="utf-8")
        self.checkpoints.chmod(0o600)
        self.refused("checkpoint_corrupt", self.run_flow)
        self.assertEqual(self.ran, [])
        self.assertFalse(self.locks.exists())

    def test_a_file_that_goes_bad_while_leasing_is_refused_and_the_lease_returned(self) -> None:
        def _acquire(*args, **kwargs):
            self.checkpoints.write_text("{", encoding="utf-8")
            return acquire_lock(*args, **kwargs)

        with mock.patch.object(lock, "acquire_lock", _acquire):
            self.refused("checkpoint_corrupt", self.run_flow)
        self.assertEqual(self.ran, [])
        self.assert_released()

    def test_completed_stages_that_skip_a_stage_are_refused(self) -> None:
        self.interrupt_stage_two()
        two = replace(load_stage_checkpoint(self.checkpoints), status="completed", interruption_reason=None,
                      completed_at_utc="2026-01-01T00:00:00Z")
        self.checkpoints.unlink()
        write_stage_checkpoint(self.checkpoints, two)
        self.refused("checkpoint_mismatch", self.run_flow)

    def test_failed_revalidation_reuses_nothing_and_keeps_the_checkpoints(self) -> None:
        self.interrupt_stage_two()
        saved = self.checkpoints.read_bytes()
        for outcome in ({"return_value": False}, {"return_value": None}, {"side_effect": AdbError("gone")}):
            hook = mock.Mock(**outcome)
            result = self.run_flow(revalidate_fn=hook)
            self.assert_stages(result, "interrupted_transport", "skipped", "skipped")
            self.assertEqual((result["skipped_stages"], result["completed_stages"]), ([], [1]))
            hook.assert_called_once_with()
        self.assertEqual(self.checkpoints.read_bytes(), saved)
        self.assertEqual(self.run_flow(revalidate_fn=lambda: True)["verdict"], "completed")
        self.assertTrue(all(c.revalidated for c in load_stage_checkpoints(self.checkpoints)))
        self.assertEqual(self.ran, ["one", "two", "two"])

    def test_failed_stage_is_recorded_and_runs_again(self) -> None:
        def _broken(ctx):
            ctx.adb.shell("broken")

        self.behaviour["one"].append(_broken)
        self.assert_stages(self.run_flow(), "stage_failed", "failed", "skipped")
        self.assertEqual(load_stage_checkpoint(self.checkpoints).status, "failed")
        self.assert_stages(self.run_flow(), "completed", "completed", "completed")

    def test_a_stage_that_ends_after_a_breach_is_not_completed(self) -> None:
        def _hot(ctx):
            (self.state / "temp").write_text("50.0", encoding="utf-8")
            ctx.cancel.wait(30)

        self.behaviour["two"].append(_hot)
        result = self.run_flow()
        self.assertEqual((result["verdict"], result["completed_stages"]), ("thermal_abort", [1]))
        self.assertEqual(load_stage_checkpoint(self.checkpoints).interruption_reason, "thermal_abort")

    def test_a_lost_lease_never_writes_the_file(self) -> None:
        lost = LockError("lease is gone", reason="generation_mismatch")
        with mock.patch.object(vitals, "attach_stage_checkpoint", side_effect=lost):
            result = self.run_flow()
        self.assertEqual((result["verdict"], result["completed_stages"]), ("lease_lost", []), result)
        self.assertEqual(self.ran, ["one"])
        self.assertFalse(self.checkpoints.exists())

    def test_without_the_new_options_nothing_is_written_or_probed(self) -> None:
        self.behaviour["two"].append(self.unplug)
        result = self.run_flow(checkpoint_path=None)
        self.assertIn(result["verdict"], ("stage_failed", "thermal_abort"))
        self.assertEqual((result["resumed_from_checkpoint"], result["host_stall"]), (False, None))
        self.assertFalse(self.checkpoints.exists())


class ReconnectTests(WorkflowCase):
    def test_reconnects_once_and_repeats_only_the_interrupted_stage(self) -> None:
        self.behaviour["two"].append(self.unplug)
        revalidate = mock.Mock(return_value=True)
        result = self.run_flow(reconnect_fn=self.replug, revalidate_fn=revalidate, max_reconnect_attempts=1)
        self.assert_stages(result, "completed", "completed", "completed")
        self.assertEqual(self.ran, ["one", "two", "two"])
        self.assertEqual([i["outcome"] for i in result["interruptions"]], ["reconnected"])
        revalidate.assert_called_once_with()
        self.assertEqual([c.revalidated for c in load_stage_checkpoints(self.checkpoints)], [False, True])
        self.assert_released()

    def test_a_silent_drop_is_seen_by_the_sampler(self) -> None:
        def _quiet(ctx):
            self.unplug()
            ctx.cancel.wait(30)

        self.behaviour["one"].append(_quiet)
        result = self.run_flow(reconnect_fn=self.replug, max_reconnect_attempts=1)
        self.assertEqual((result["verdict"], self.ran), ("completed", ["one", "one", "two"]), result)

    def test_failed_revalidation_stops_and_keeps_the_checkpoints(self) -> None:
        self.behaviour["two"].append(self.unplug)
        result = self.run_flow(
            reconnect_fn=self.replug, revalidate_fn=lambda: False, max_reconnect_attempts=3
        )
        self.assertEqual((result["verdict"], result["completed_stages"]), ("interrupted_transport", [1]))
        self.assertEqual([i["outcome"] for i in result["interruptions"]], ["not_revalidated"])
        self.assertEqual(self.ran, ["one", "two"])
        self.assertEqual(load_stage_checkpoint(self.checkpoints, stage_index=1).status, "completed")

    def test_attempts_are_bounded(self) -> None:
        self.behaviour["two"].append(self.unplug)
        for outcome in ({"return_value": False}, {"side_effect": AdbError("still gone")}):
            reconnect = mock.Mock(**outcome)
            result = self.run_flow(reconnect_fn=reconnect, max_reconnect_attempts=3)
            self.assertEqual((result["verdict"], reconnect.call_count), ("interrupted_transport", 3), result)
            self.assertEqual(result["completed_stages"], [1])
        self.replug()
        self.assertEqual(self.run_flow()["verdict"], "completed")
        self.assertEqual(self.ran, ["one", "two", "two"], "a run that starts unplugged runs no stage")

    def test_pre_checks_must_hold_again_after_a_reconnect(self) -> None:
        def _replug_locked() -> bool:
            (self.state / "locked").write_text("true", encoding="utf-8")
            return self.replug()

        self.behaviour["one"].append(self.unplug)
        spec = self.spec(pre_checks=[{"category": "screen_lock_observation", "target": "keyguard"}])
        result = self.run_flow(spec, reconnect_fn=_replug_locked, max_reconnect_attempts=2)
        self.assertEqual((result["exit_code"], result["handoff"]["handoff_code"]), (20, WAIT_UNLOCK), result)
        self.assertEqual(self.ran, ["one"])

    def test_a_replug_handoff_counts_as_a_lost_link(self) -> None:
        def _replug_wanted(_ctx):
            raise OwnerHandoff(WAIT_USB_REPLUG, device=KEY)

        self.behaviour["one"].append(_replug_wanted)
        result = self.run_flow(reconnect_fn=lambda: True, max_reconnect_attempts=1)
        self.assertEqual((result["verdict"], result["exit_code"], result["handoff"]), ("completed", 0, None), result)

    def test_a_stage_that_may_still_run_is_never_repeated(self) -> None:
        def _unsettled(_ctx):
            self.unplug()
            raise vitals._StageUnsettledError("may still be running")

        self.behaviour["two"].append(_unsettled)
        reconnect = mock.Mock(side_effect=self.replug)
        result = self.run_flow(reconnect_fn=reconnect, max_reconnect_attempts=1)
        self.assertEqual((result["verdict"], result["teardown"]), ("interrupted_transport", "wait_restore"), result)
        reconnect.assert_not_called()

    def test_bad_options_are_refused_before_the_lease(self) -> None:
        for kwargs in (
            {"max_reconnect_attempts": 1},
            {"max_reconnect_attempts": -1, "reconnect_fn": self.replug},
            {"max_reconnect_attempts": True, "reconnect_fn": self.replug},
            {"reconnect_fn": "replug"},
            {"revalidate_fn": 1},
            {"host_stall_timeout_s": 0},
            {"host_stall_timeout_s": float("inf")},
            {"artifact_digests": {"app": "short"}},
            {"artifact_digests": {"output:app": DIGEST_A}},
            {"artifact_digests": DIGEST_A},
            {"block_position": "A1"},
        ):
            with self.subTest(kwargs), self.assertRaises(ValueError):
                self.run_flow(**kwargs)
        self.assertFalse(self.locks.exists())


class HostStallTests(WorkflowCase):
    def setUp(self) -> None:
        super().setUp()
        self.skew = 0.0
        real = vitals._host_clock
        self.start(mock.patch.object(vitals, "_host_clock", lambda: real() + self.skew))

    def sleep_host(self, *_args) -> None:
        self.skew += 3600.0

    def test_stall_between_stages_stops_before_the_next_one(self) -> None:
        def _write(path, item):
            write_stage_checkpoint(path, item)
            if len(self.ran) == 1:
                self.sleep_host()

        with mock.patch.object(vitals, "write_stage_checkpoint", _write):
            result = self.run_flow(host_stall_timeout_s=60)
        self.assert_stages(result, "host_stall", "completed", "skipped")
        self.assertEqual((result["exit_code"], result["host_stall_detected"]), (4, True))
        self.assertGreater(result["host_stall"]["max_gap_ms"], 3_000_000)
        self.assertEqual((self.ran, result["completed_stages"]), (["one"], [1]))
        self.assertEqual([c.status for c in load_stage_checkpoints(self.checkpoints)], ["completed"])
        self.assert_released()
        self.assert_stages(self.run_flow(host_stall_timeout_s=60), "completed", "checkpointed", "completed")

    def test_a_stage_that_was_running_during_a_stall_does_not_count(self) -> None:
        self.behaviour["two"].append(self.sleep_host)
        result = self.run_flow(host_stall_timeout_s=60)
        self.assertEqual((result["verdict"], result["completed_stages"]), ("host_stall", [1]), result)
        self.assertEqual(load_stage_checkpoint(self.checkpoints).status, "interrupted")

    def test_a_slow_hook_and_an_unset_limit_are_not_stalls(self) -> None:
        self.behaviour["one"].append(self.unplug)

        def _slow_replug() -> bool:
            self.sleep_host()
            return self.replug()

        result = self.run_flow(host_stall_timeout_s=60, reconnect_fn=_slow_replug, max_reconnect_attempts=1)
        self.assertEqual((result["verdict"], result["host_stall_detected"]), ("completed", False), result)
        self.checkpoints.unlink()
        self.behaviour["one"].append(self.sleep_host)
        self.assertEqual(self.run_flow()["verdict"], "completed")

    def test_waiting_for_a_late_stage_to_stop_is_not_a_stall(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        self.behaviour["one"].append(lambda _ctx: release.wait(30))
        stages = [{"op": "test.one", "deadline_s": 0.1}]
        with mock.patch.object(vitals, "_STAGE_STOP_LIMIT_S", 2.5):
            result = self.run_flow(self.spec(stages=stages), host_stall_timeout_s=2.0)
        self.assertEqual((result["verdict"], result["host_stall_detected"]), ("stage_timeout", False), result)


if __name__ == "__main__":
    unittest.main()
