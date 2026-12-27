"""`phonelab push`: every test drives real local processes through a fake adb; no device is contacted."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from phonelab import exec_cmd, push_cmd
from phonelab.__main__ import build_parser, main as cli_main
from phonelab.exec_cmd import (
    EXIT_DEVICE_HUNG,
    EXIT_LOCK_ERROR,
    EXIT_ROLE_DENIED,
    EXIT_TIMEOUT_KILLED,
    ExecOptions,
)
from phonelab.lock import LockError, lock_status
from phonelab.push_cmd import path_denial, run_push
from phonelab.registry import EXIT_CODES, TYPED_SPECS_BY_PATH, verify_typed_spec_parity
from tests import test_exec
from tests.test_exec import KEY, OTHER_SERIAL, OWNER, REPO_ROOT, SERIAL, ExecCase

RESULT_KEYS = {
    "schema", "ok", "exit_code", "command", "status", "local_path", "remote_path", "bytes", "sha256", "elapsed_s",
    "lease_renewals", "remote_cleanup", "warnings", "redacted",
}
NEW, OLD = b"new content\n", b"old content\n"
TARGET = "/data/local/tmp/bench"

# Keeps the two allowed device directories below $FAKE_DEVICE_STATE/fs. Like adbd, it writes to the target directly.
FAKE_ADB = """\
#!/bin/sh
state=$FAKE_DEVICE_STATE
fs=$state/fs
[ "$1" = "-s" ] || exit 64
shift 2
printf '%s\\n' "$*" >> "$state/calls"
[ -f "$state/hung" ] && exec sleep 30
verb=$1
shift
if [ "$verb" = push ]; then
  if [ -f "$state/push_fails" ]; then
    echo "adb: error: failed to copy '$1' to '$2': remote couldn't create file: Permission denied" >&2
    exit 1
  fi
  mkdir -p "$fs${{2%/*}}"
  cp -p "$1" "$fs$2"
  [ -f "$state/push_corrupts" ] && echo x >> "$fs$2"
  [ -f "$state/device_dies" ] && : > "$state/hung"
  [ -f "$state/push_hangs" ] && exec sleep 30
  exit 0
fi
[ "$verb" = shell ] || exit 64
[ "$*" = true ] && exit 0
[ -f "$state/shell_says_nothing" ] && exit 0
PATH="{bin}:$PATH" exec /bin/sh -c "$(printf '%s' "$*" | sed "s#/data/local/tmp#$fs&#g; s#/sdcard/Download#$fs&#g")"
"""

FAKE_SHA256SUM = """\
#!{python} -ES
import hashlib, sys
print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest(), "", sys.argv[1])
"""


def setUpModule():
    test_exec.setUpModule()
    tools = test_exec._TOOLS
    adb = test_exec._script(tools / "push-adb", FAKE_ADB.format(bin=tools))
    sha256sum = test_exec._script(tools / "sha256sum", FAKE_SHA256SUM.format(python=sys.executable))
    env = {**os.environ, "FAKE_DEVICE_STATE": str(tools)}
    for argv in ([adb, "-s", SERIAL, "shell", "true"], [sha256sum, str(adb)]):
        subprocess.run(argv, env=env, check=True, stdout=subprocess.DEVNULL)


class PushCase(ExecCase):
    def setUp(self):
        super().setUp()
        self.adb.adb = str(test_exec._TOOLS / "push-adb")
        self.local = self.root / "bench"
        self.local.write_bytes(NEW)
        self.local.chmod(0o755)

    def device(self, path: str = TARGET) -> Path:
        return Path(f"{self.state}/fs{path}")

    def put_on_device(self, content: bytes = OLD, path: str = TARGET) -> Path:
        target = self.device(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return target

    def leftovers(self) -> list[str]:
        return [path.name for path in (self.state / "fs").rglob(".phonelab-push-*")]

    def push(self, remote: str = TARGET, *, owner: str | None = OWNER, no_lock: bool = False, **limits):
        options = ExecOptions(**{
            "timeout_s": 20.0, "host_grace_s": 0.0, "probe_interval_s": 0.0, "probe_timeout_s": 0.5,
            "term_grace_s": 0.05, **limits,
        })
        return run_push(self.adb, self.local, remote, owner=owner, options=options, lock_dir=self.locks, no_lock=no_lock)


class CopyTests(PushCase):
    def test_success_copies_content_and_mode_and_reports_the_digest(self):
        self.lease()
        res = self.push()
        self.assertEqual((res["status"], res["exit_code"], res["ok"]), ("ok", 0, True))
        self.assertEqual((res["bytes"], res["sha256"]), (len(NEW), hashlib.sha256(NEW).hexdigest()))
        self.assertEqual((res["remote_path"], res["remote_cleanup"]), (TARGET, None))
        self.assertEqual(set(res), RESULT_KEYS)
        self.assertEqual(self.device().read_bytes(), NEW)
        self.assertTrue(os.access(self.device(), os.X_OK), "an executable must stay executable")
        self.assertEqual(self.leftovers(), [])
        self.assertTrue(lock_status(KEY, lock_dir=self.locks)["locked"], "push must not release the caller's lease")

    def test_trailing_slash_keeps_the_name_and_odd_names_stay_literal(self):
        self.lease()
        for remote, target in (
            ("/data/local/tmp/", TARGET),
            ("/sdcard/Download/", "/sdcard/Download/bench"),
            ("/data/local/tmp/new dir/it's $HOME;`id`*.bin", "/data/local/tmp/new dir/it's $HOME;`id`*.bin"),
        ):
            with self.subTest(remote):
                res = self.push(remote)
                self.assertEqual((res["status"], res["remote_path"]), ("ok", target))
                self.assertEqual(self.device(target).read_bytes(), NEW)

    def test_the_old_file_is_replaced_only_by_a_verified_copy(self):
        self.lease()
        self.put_on_device()
        self.flag("push_corrupts")
        res = self.push()
        self.assertEqual((res["status"], res["exit_code"], res["reason"]), ("failed", 1, "sha256_mismatch"))
        self.assertEqual((res["remote_cleanup"], res["sha256"]), ("cleaned", None))
        self.assertEqual((self.device().read_bytes(), self.leftovers()), (OLD, []))
        (self.state / "push_corrupts").unlink()
        self.assertEqual(self.push()["status"], "ok")
        self.assertEqual(self.device().read_bytes(), NEW)

    def test_a_failed_copy_names_the_files_as_the_caller_did(self):
        self.lease()
        self.flag("push_fails")
        with contextlib.chdir(self.root):
            self.local = Path("bench")
            res = self.push()
        self.assertEqual((res["status"], res["exit_code"], res["reason"]), ("failed", 1, "copy_failed"))
        self.assertEqual(res["error"], f"the copy failed: failed to copy 'bench' to '{TARGET}': "
                                       "remote couldn't create file: Permission denied")

    def test_a_local_file_that_vanished_is_reported(self):
        self.lease()
        self.local.unlink()
        self.assertEqual(self.push()["reason"], "local_file_error")
        self.assertEqual(self.calls(), "")


class PathGuardTests(PushCase):
    def test_only_plain_paths_below_the_allowed_directories_are_accepted(self):
        for path in (TARGET, "/data/local/tmp/a/b.so", "/sdcard/Download/m 1.bin", "/data/local/tmp/..x"):
            self.assertIsNone(path_denial(path), path)
        self.lease()
        for path in (
            "/system/bin/sh", "/vendor/lib64/hw/vulkan.so", "/data/adb/modules/x", "/data/data/com.example.app/x",
            "/data/local/x", "/data/local/tmpx/y", "/sdcard/x", "/sdcard/DCIM/x",
            "/data/local/tmp/../../adb/x", "/data/local/tmp/./x", "/data/local/tmp//x", "//data/local/tmp/x",
            "/data/local/tmp", "/data/local/tmp/..", "/data/local/tmp/a\nb", "/data/local/tmp/a\0b", "/data/local/tmp//",
            "data/local/tmp/x", "bench", "",
        ):
            with self.subTest(path):
                res = self.push(path)
                self.assertEqual((res["status"], res["exit_code"]), ("path_denied", 3))
                self.assertEqual((res["ok"], res["reason"], res["retryable"]), (False, "path_forbidden", False))
                self.assertTrue(RESULT_KEYS <= set(res))
        self.assertEqual(self.calls(), "", "a refused path must not reach the device")

    def assert_nothing_written(self, res):
        self.assertEqual((res["status"], res["exit_code"], res["remote_cleanup"]), ("path_denied", 3, None))
        self.assertNotIn("push ", self.calls())

    def test_symlinks_on_the_device_do_not_lead_out(self):
        self.lease()
        outside = self.state / "outside"
        outside.mkdir()
        self.put_on_device()
        self.device("/data/local/tmp/link").symlink_to(outside)
        self.device("/data/local/tmp/link.so").symlink_to(outside / "lib.so")
        for path in ("/data/local/tmp/link/lib.so", "/data/local/tmp/link/new/lib.so", "/data/local/tmp/link.so"):
            with self.subTest(path):
                res = self.push(path)
                self.assert_nothing_written(res)
                self.assertIn("symlink", res["error"])
        self.assertEqual(list(outside.iterdir()), [])

    def test_a_directory_is_not_a_target(self):
        self.lease()
        self.put_on_device(path="/data/local/tmp/models/x")
        res = self.push("/data/local/tmp/models")
        self.assert_nothing_written(res)
        self.assertIn("is a directory", res["error"])

    def test_an_incomplete_check_fails_closed(self):
        self.lease()
        self.flag("shell_says_nothing")
        res = self.push()
        self.assertEqual((res["status"], res["reason"]), ("failed", "check_failed"))
        self.assertNotIn("push ", self.calls())


class WatchdogTests(PushCase):
    def test_timeout_stops_the_copy_and_keeps_the_old_file(self):
        self.lease()
        self.put_on_device()
        self.flag("push_hangs")
        t0 = time.monotonic()
        res = self.push(timeout_s=1.0)
        self.assertEqual((res["status"], res["exit_code"]), ("timeout_killed", EXIT_TIMEOUT_KILLED))
        self.assertEqual((res["remote_cleanup"], res["sha256"]), ("cleaned", None))
        self.assertEqual((self.device().read_bytes(), self.leftovers()), (OLD, []))
        self.assertLess(time.monotonic() - t0, 10)

    def test_a_dead_device_is_reported_as_hung(self):
        self.lease()
        self.flag("push_hangs")
        self.flag("device_dies")
        res = self.push(timeout_s=1.0)
        self.assertEqual((res["status"], res["exit_code"]), ("device_hung", EXIT_DEVICE_HUNG))
        self.assertEqual(res["remote_cleanup"], "device_unresponsive")

    def test_failed_probes_stop_the_copy_long_before_the_timeout(self):
        self.lease()
        self.flag("push_hangs")
        self.flag("device_dies")
        res = self.push(timeout_s=600.0, probe_interval_s=0.1)
        self.assertEqual(res["status"], "device_hung")
        self.assertLess(res["elapsed_s"], 10)

    def test_renew_lease_outlives_the_original_ttl(self):
        self.lease(ttl_s=2.0)
        self.flag("push_hangs")
        res = self.push(timeout_s=3.0, renew_lease=True)
        self.assertEqual((res["status"], res["warnings"]), ("timeout_killed", []))
        self.assertGreaterEqual(res["lease_renewals"], 3)
        self.assertTrue(lock_status(KEY, lock_dir=self.locks)["locked"])

    def test_short_lease_without_renewal_warns(self):
        self.lease(ttl_s=10)
        self.assertIn("--renew-lease", self.push()["warnings"][0])

    def test_lost_lease_stops_the_copy(self):
        self.lease(ttl_s=5)
        self.put_on_device()
        self.flag("push_hangs")
        real = exec_cmd.renew_lock

        def _lost_while_copying(*args, **kwargs):
            if self.leftovers():
                raise LockError("gone", reason="owner_mismatch")
            return real(*args, **kwargs)

        with mock.patch.object(exec_cmd, "renew_lock", _lost_while_copying):
            res = self.push(renew_lease=True)
        self.assertEqual((res["status"], res["exit_code"], res["reason"]), ("lock_error", 4, "lease_lost"))
        self.assertEqual((self.device().read_bytes(), self.leftovers()), (OLD, []))

    def test_sigterm_removes_the_partial_copy(self):
        self.lease()
        self.put_on_device()
        self.flag("push_hangs")
        code = textwrap.dedent(f"""
            from phonelab.adb import Adb
            from phonelab.push_cmd import run_push
            adb = Adb(serial={SERIAL!r}, adb={self.adb.adb!r})
            adb.lock_key = {KEY!r}
            run_push(adb, {str(self.local)!r}, {TARGET!r}, owner={OWNER!r}, lock_dir={str(self.locks)!r})
        """)
        proc = subprocess.Popen([sys.executable, "-c", code], cwd=REPO_ROOT, stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.assertTrue(test_exec._wait_until(self.leftovers, 10))
        proc.send_signal(signal.SIGTERM)
        self.assertNotEqual(proc.wait(10), 0)
        self.assertIn("remote_cleanup=cleaned", proc.stderr.read())
        self.assertEqual((self.device().read_bytes(), self.leftovers()), (OLD, []))

    def test_interrupt_between_a_timeout_and_its_cleanup(self):
        self.lease()
        self.flag("push_hangs")
        with (
            mock.patch.object(push_cmd, "_adbd_answers", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.push(timeout_s=1.0)
        self.assertEqual(self.leftovers(), [])


class GateTests(PushCase):
    """The gates of `exec`: the exact lab role first, then a live lease of the caller."""

    def assert_refused(self, res, status: str, code: int, reason: str):
        self.assertEqual((res["status"], res["exit_code"], res["reason"]), (status, code, reason))
        self.assertFalse(res["ok"])
        self.assertTrue(RESULT_KEYS <= set(res))
        self.assertNotIn(SERIAL, json.dumps(res))
        self.assertEqual(self.calls(), "", "a refused push must not reach the device")

    def test_every_device_that_is_not_an_exact_lab_entry_is_refused_despite_a_lease(self):
        self.lease()
        entry = {"alias": KEY, "codename": KEY, "serial": SERIAL}
        pools = {
            "personal": [{**entry, "role": "personal"}],
            "role missing": [entry],
            "unknown role": [{**entry, "role": "LAB"}],
            "unlisted": [],
            "lab phone with the same codename but another serial": [{**entry, "role": "lab", "serial": OTHER_SERIAL}],
            "listed twice": [{**entry, "role": "lab"}, {**entry, "alias": "twin", "role": "personal"}],
        }
        for name, devices in pools.items():
            self.pool.write_text(json.dumps({"devices": devices}), encoding="utf-8")
            with self.subTest(name):
                self.assert_refused(self.push(), "role_denied", EXIT_ROLE_DENIED, "role_forbidden")
        self.pool.unlink()
        self.assert_refused(self.push(), "role_denied", EXIT_ROLE_DENIED, "role_forbidden")

    def test_role_is_checked_before_the_lease_and_the_path(self):
        self.write_pool("personal")
        self.assert_refused(self.push("/system/bin/sh"), "role_denied", EXIT_ROLE_DENIED, "role_forbidden")

    def test_a_live_lease_of_the_caller_is_required_and_never_acquired(self):
        self.assert_refused(self.push(), "lock_error", EXIT_LOCK_ERROR, "not_locked")
        self.assertFalse(lock_status(KEY, lock_dir=self.locks)["locked"])
        self.lease(owner="agent-b")
        self.assert_refused(self.push(), "lock_error", EXIT_LOCK_ERROR, "owner_mismatch")
        self.assert_refused(self.push(owner=None), "lock_error", EXIT_LOCK_ERROR, "owner_required")
        res = self.push(owner="agent-b", no_lock=True)
        self.assert_refused(res, "lock_error", EXIT_LOCK_ERROR, "lease_required")
        self.assertIn("push always requires a lease", res["error"])


class CliTests(PushCase):
    def cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("phonelab.__main__._resolve_adb", return_value=self.adb) as self.resolve,
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = cli_main(["push", "--lock-dir", str(self.locks), "--lock-owner", OWNER, *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_json_and_text_output(self):
        self.lease()
        rc, out, _err = self.cli("--json", str(self.local), "/data/local/tmp/")
        self.assertEqual((rc, json.loads(out)["status"], json.loads(out)["remote_path"]), (0, "ok", TARGET))
        rc, out, err = self.cli("--renew-lease", "--timeout", "60", str(self.local), TARGET)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(out, f"{TARGET}: pushed {len(NEW)} bytes, sha256 {hashlib.sha256(NEW).hexdigest()}\n")
        self.flag("push_fails")
        rc, out, err = self.cli(str(self.local), TARGET)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("phonelab push: status=failed exit=1", err)

    def assert_cli_refused(self, status: str, *argv: str, resolved: bool = False):
        rc, out, _err = self.cli("--json", *argv)
        res = json.loads(out)
        self.assertEqual((rc, res["status"]), (3, status))
        self.assertTrue(RESULT_KEYS <= set(res))
        self.assertNotIn(SERIAL, out)
        self.assertEqual(self.resolve.called, resolved, "adb device resolution")
        self.assertEqual(self.calls(), "")

    def test_personal_device_is_refused_before_adb_is_started(self):
        self.lease()
        lab = {"alias": "other-lab", "role": "lab", "serial": OTHER_SERIAL}
        personal = {"alias": "yogi", "codename": KEY, "role": "personal", "serial": SERIAL}
        self.pool.write_text(json.dumps({"devices": [lab, personal]}), encoding="utf-8")
        files = (str(self.local), TARGET)
        self.assert_cli_refused("role_denied", "--device", "yogi", *files)
        self.assert_cli_refused("role_denied", "--serial", SERIAL, *files)
        self.assert_cli_refused("role_denied", "--serial", "SYNTH_UNLISTED", *files)
        self.assert_cli_refused("role_denied", "--device", "yogi", str(self.local), "/system/bin/sh")
        with mock.patch.dict(os.environ, {"ANDROID_SERIAL": SERIAL}):
            self.assert_cli_refused("role_denied", *files)
        # Without a decisive selector the exact serial is known only after resolution.
        self.assert_cli_refused("role_denied", *files, resolved=True)
        self.assert_cli_refused("role_denied", "--device", "other-lab", *files, resolved=True)
        self.write_pool("personal")
        self.assert_cli_refused("role_denied", *files)

    def test_forbidden_path_is_refused_before_adb_is_started(self):
        self.lease()
        self.assert_cli_refused("path_denied", "--device", KEY, str(self.local), "/system/bin/sh")
        rc, out, err = self.cli("--device", KEY, str(self.local), "/data/local/tmp")
        self.assertEqual((rc, out), (3, ""))
        self.assertIn("next: name a file below /data/local/tmp or /sdcard/Download", err)

    def test_usage_errors_exit_2_without_touching_a_device(self):
        self.lease()
        for argv in (
            [str(self.root / "missing"), TARGET], [str(self.root), TARGET], [str(self.local)],
            ["--timeout", "0", str(self.local), TARGET], ["--timeout", "nan", str(self.local), TARGET],
        ):
            self.assertEqual(self.cli(*argv)[0], 2, argv)
        self.assertEqual(self.calls(), "")

    def test_spec_matches_the_parser_and_documents_every_exit_code(self):
        self.assertEqual(verify_typed_spec_parity(build_parser()), [])
        spec = TYPED_SPECS_BY_PATH[("push",)]
        self.assertTrue(spec.mutating and spec.uses_lock)
        reachable = {status: code for status, code in push_cmd._EXIT_CODES.items() if status != "stall_timeout"}
        self.assertEqual({str(code) for code in reachable.values()} | {"2"}, set(spec.exit_codes))
        for code in ("30", "32"):
            self.assertIn("`push`", EXIT_CODES[code])


if __name__ == "__main__":
    unittest.main()
