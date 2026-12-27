"""`phonelab exec`: every test drives real local processes through a fake adb; no device is contacted."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from phonelab import exec_cmd
from phonelab.__main__ import build_parser, main as cli_main
from phonelab.adb import Adb
from phonelab.exec_cmd import (
    EXIT_DEVICE_HUNG,
    EXIT_LOCK_ERROR,
    EXIT_ROLE_DENIED,
    EXIT_STALL_TIMEOUT,
    EXIT_TIMEOUT_KILLED,
    STATUS_EXIT_CODES,
    ExecOptions,
    build_remote_command,
    run_exec,
)
from phonelab.lock import LockError, acquire_lock, lock_status, release_lock
from phonelab.registry import EXIT_CODES, TYPED_SPECS_BY_PATH, verify_typed_spec_parity

REPO_ROOT = Path(__file__).resolve().parent.parent
SERIAL = "SYNTH_EXEC_SERIAL_01"
OTHER_SERIAL = "SYNTH_EXEC_SERIAL_02"
KEY = "synth-lab"
OWNER = "agent-a"
IGNORES_TERM = "trap '' TERM; echo started; while :; do sleep 0.05; done"

RESULT_KEYS = {
    "schema", "ok", "exit_code", "command", "status", "remote_exit_code", "elapsed_s", "stdout", "stderr",
    "stdout_truncated", "stderr_truncated", "timed_out_by", "device_timeout", "probe_failures",
    "lease_renewals", "remote_cleanup", "faults", "recovery", "warnings", "redacted",
}

# Runs wrapped commands and cleanup on the fake device; everything else gets canned answers.
FAKE_ADB = """\
#!/bin/sh
state=$FAKE_DEVICE_STATE
[ "$1" = "-s" ] || exit 64
shift 2
printf '%s\\n' "$*" >> "$state/calls"
verb=$1
shift
if [ "$verb" = reboot ]; then
  [ -f "$state/reboot_fails" ] && exit 1
  rm -f "$state/hung"
  exit 0
fi
[ "$verb" = shell ] || exit 64
if [ "$*" = true ]; then
  [ -f "$state/hung" ] && exec sleep 30
  [ -f "$state/offline" ] && exit 1
  exit 0
fi
case "$*" in
  *phonelab-exec-*|"for n in "*) PATH="{bin}:$PATH" exec "{bin}/adbd" "$*" ;;
  "getprop sys.boot_completed"*) cat "$state/boot" ;;
  logcat*) [ -f "$state/logcat_hangs" ] && exec sleep 30; cat "$state/logcat" 2>/dev/null; exit 0 ;;
  *) exit 0 ;;
esac
"""

# Mirrors adbd: every shell leads its own session, and losing the client hangs up only that first process.
FAKE_ADBD = """\
#!{python} -ES
import os, shutil, signal, subprocess, sys, threading, time
state = os.environ["FAKE_DEVICE_STATE"]
def flagged(name, verb):
    return verb in sys.argv[1] and os.path.exists(os.path.join(state, name))
if flagged("slow_cleanup", "for n in "):
    time.sleep(0.5)
client, code, out, err = os.pipe(), os.pipe(), os.pipe(), os.pipe()
if os.fork():
    for _read_end, write_end in (code, out, err):
        os.close(write_end)
    if flagged("slow_link", "phonelab-exec-"):
        time.sleep(1.5)
    relays = [threading.Thread(target=shutil.copyfileobj, args=(open(pipe[0], "rb", 0), open(fd, "wb", 0)))
              for pipe, fd in ((out, 1), (err, 2))]
    for relay in relays:
        relay.start()
    while flagged("client_dies", "phonelab-exec-"):
        if os.path.exists(os.path.join(state, "pid")):
            os.kill(os.getpid(), signal.SIGKILL)
        time.sleep(0.02)
    for relay in relays:
        relay.join()
    sys.exit(int(os.read(code[0], 8) or 255))
os.setsid()
signal.signal(signal.SIGHUP, signal.SIG_DFL)
os.close(client[1])
null = os.open(os.devnull, os.O_RDWR)
for host_fd in (0, 1, 2):
    os.dup2(null, host_fd)
shell = subprocess.Popen(["/bin/sh", "-c", sys.argv[1]], stdout=out[1], stderr=err[1], start_new_session=True)
for pipe in (out, err):
    for end in pipe:
        os.close(end)
with open(os.path.join(state, "sessions"), "a") as log:
    log.write(f"{{shell.pid}}\\n")
def hang_up():
    os.read(client[0], 1)
    shell.send_signal(signal.SIGHUP)
threading.Thread(target=hang_up, daemon=True).start()
status = shell.wait()
os.write(code[1], b"%d" % (status if status >= 0 else 128 - status))
os._exit(0)
"""

# Mirrors `ps -s SID,... -o pgid=`, which toybox has and macOS lacks.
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

# Mirrors toybox: 124 after TERM, 137 after KILL, and it ends with its direct child. Android 14 and later put
# the command in its own process group and signal that; before, `timeout` led the group and signalled one pid.
FAKE_TIMEOUT = """\
#!{python} -ES
import os, signal, subprocess, sys
state = os.environ["FAKE_DEVICE_STATE"]
args = sys.argv[1:]
kill_after, sig = None, signal.SIGTERM
while args[0].startswith("-"):
    flag, value, args = args[0], args[1], args[2:]
    if os.path.exists(os.path.join(state, "no" + flag)):
        sys.exit(125)
    if flag == "-k":
        kill_after = float(value)
    else:
        sig = signal.SIGKILL
old = os.path.exists(os.path.join(state, "android13"))
kill = os.kill if old else os.killpg
if old and os.getpgrp() != os.getpid():
    os.setpgid(0, 0)
child = subprocess.Popen(args[1:], preexec_fn=None if old else lambda: os.setpgid(0, 0))
code = 0
try:
    child.wait(float(args[0]))
except subprocess.TimeoutExpired:
    code = 137 if sig == signal.SIGKILL else 124
    kill(child.pid, sig)
    try:
        child.wait(kill_after)
    except subprocess.TimeoutExpired:
        code = 137
        kill(child.pid, signal.SIGKILL)
        child.wait()
sys.exit(code or child.returncode)
"""


_TOOLS: Path


def _script(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def setUpModule():
    """Create the fake tools once and warm them up: macOS scans a new executable on its first run."""
    global _TOOLS
    tmp = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(tmp.cleanup)
    _TOOLS = Path(tmp.name).resolve()
    _script(_TOOLS / "adb", FAKE_ADB.format(bin=_TOOLS))
    for name, text in (("adbd", FAKE_ADBD), ("ps", FAKE_PS), ("timeout", FAKE_TIMEOUT)):
        _script(_TOOLS / name, text.format(python=sys.executable))
    env = {**os.environ, "FAKE_DEVICE_STATE": str(_TOOLS)}
    for argv in (["adb", "-s", SERIAL, "shell", "true"], ["adbd", "true"], ["ps", "-s", "1", "-o", "pgid="],
                 ["timeout", "-k", "1", "5", "true"]):
        subprocess.run([str(_TOOLS / argv[0]), *argv[1:]], env=env, check=True, stdout=subprocess.DEVNULL)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class ExecCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state, self.locks = self.root / "state", self.root / "locks"
        self.state.mkdir()
        self.adb = Adb(serial=SERIAL, adb=str(_TOOLS / "adb"))
        self.adb.lock_key = self.adb.tag = KEY
        self.pool = self.root / "pool.json"
        self.write_pool("lab")
        env = mock.patch.dict(os.environ, {
            "PHONELAB_POOL_CONFIG": str(self.pool),
            "FAKE_DEVICE_STATE": str(self.state),
        })
        env.start()
        self.addCleanup(env.stop)
        for name in [n for n in os.environ if n.startswith("PHONELAB_LEASE_") or n == "ANDROID_SERIAL"]:
            del os.environ[name]
        self.addCleanup(self.stop_device_processes)

    def stop_device_processes(self):
        """A "hung" device keeps its command by design; do not leave that running on the test machine."""
        log = self.state / "sessions"
        if not log.exists():
            return
        sessions = ",".join(log.read_text(encoding="utf-8").split())
        listing = subprocess.run([str(_TOOLS / "ps"), "-s", sessions, "-o", "pgid="], capture_output=True, text=True)
        for pgid in set(listing.stdout.split()):
            with contextlib.suppress(OSError):
                os.killpg(int(pgid), signal.SIGKILL)

    def write_pool(self, role: str, serial: str = SERIAL):
        entry = {"alias": KEY, "mode": "adb", "codename": KEY, "role": role, "serial": serial}
        self.pool.write_text(json.dumps({"host": "local", "devices": [entry]}), encoding="utf-8")

    def lease(self, owner: str = OWNER, ttl_s: float = 600.0):
        return acquire_lock(KEY, owner=owner, ttl_s=ttl_s, lock_dir=self.locks)

    def flag(self, name: str, text: str = ""):
        (self.state / name).write_text(text, encoding="utf-8")

    def calls(self) -> str:
        path = self.state / "calls"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def rebooted(self) -> bool:
        return "reboot" in self.calls().splitlines()

    def exec(self, *command: str, owner: str | None = OWNER, no_lock: bool = False, **limits):
        options = ExecOptions(**{
            "timeout_s": 20.0, "kill_after_s": 0.2, "host_grace_s": 5.0, "probe_interval_s": 0.0,
            "probe_timeout_s": 0.3, "term_grace_s": 0.05, "boot_poll_s": 0.05, "boot_timeout_s": 5.0,
            "reboot_timeout_s": 2.0, "capture_faults": False, **limits,
        })
        return run_exec(self.adb, command, owner=owner, options=options, lock_dir=self.locks, no_lock=no_lock)


class NormalRunTests(ExecCase):
    def test_success_captures_streams_and_full_schema(self):
        self.lease()
        res = self.exec("echo out; echo err >&2")
        self.assertEqual((res["status"], res["exit_code"], res["remote_exit_code"]), ("ok", 0, 0))
        self.assertTrue(res["ok"])
        self.assertEqual((res["stdout"], res["stderr"]), ("out\n", "err\n"))
        self.assertEqual(res["device_timeout"], "kill_after")
        self.assertEqual(set(res), RESULT_KEYS)
        self.assertTrue(lock_status(KEY, lock_dir=self.locks)["locked"], "exec must not release the caller's lease")

    def test_nonzero_exit_passes_through(self):
        self.lease()
        res = self.exec("echo partial; exit 7")
        self.assertEqual((res["status"], res["exit_code"], res["remote_exit_code"]), ("nonzero", 7, 7))
        self.assertEqual(res["stdout"], "partial\n")
        self.assertFalse(res["ok"])

    def test_quick_exit_124_is_not_a_timeout(self):
        self.lease()
        self.assertEqual(self.exec("exit 124")["status"], "nonzero")

    def test_several_arguments_keep_their_boundaries_and_one_is_a_script(self):
        self.lease()
        self.assertEqual(self.exec("printf", "%s|", "a b", "$HOME", "it's")["stdout"], "a b|$HOME|it's|")
        self.assertEqual(self.exec("sh", "-c", "echo one; echo two")["stdout"], "one\ntwo\n")
        self.assertEqual(self.exec("printf 'x\\ny\\n' | tail -n 1")["stdout"], "y\n")

    def test_serials_and_endpoints_are_redacted(self):
        self.lease()
        res = self.exec(f"echo id={SERIAL} at 192.0.2.7:5555; echo {SERIAL} >&2")
        self.assertNotIn(SERIAL, json.dumps(res))
        self.assertNotIn("192.0.2.7", json.dumps(res))
        self.assertIn("<serial>", res["stdout"])
        self.assertTrue(res["redacted"])

    def test_large_output_is_bounded_and_marked(self):
        self.lease()
        with mock.patch.object(exec_cmd, "_STREAM_KEEP_BYTES", 1000):
            res = self.exec("echo FIRST; i=0; while [ $i -lt 2000 ]; do echo line$i; i=$((i+1)); done; echo LAST")
        self.assertTrue(res["stdout_truncated"])
        self.assertLess(len(res["stdout"]), 4000)
        self.assertTrue(res["stdout"].startswith("FIRST\n"))
        self.assertTrue(res["stdout"].endswith("LAST\n"))

    def test_truncation_never_leaves_part_of_a_serial(self):
        self.lease()
        with mock.patch.object(exec_cmd, "_STREAM_KEEP_BYTES", 100):
            res = self.exec(f"i=0; while [ $i -lt 300 ]; do echo {SERIAL}; i=$((i+1)); done")
        self.assertTrue(res["stdout_truncated"])
        self.assertEqual(set(res["stdout"].splitlines()), {"<serial>", "[... output omitted ...]"})


class LeaseTests(ExecCase):
    def assert_refused(self, res, reason):
        self.assertEqual((res["status"], res["exit_code"], res["reason"]), ("lock_error", EXIT_LOCK_ERROR, reason))
        self.assertTrue(RESULT_KEYS <= set(res))
        self.assertEqual(self.calls(), "", "nothing may reach the device without a lease")

    def test_unlocked_device_is_refused_and_not_auto_leased(self):
        self.assert_refused(self.exec("echo hi"), "not_locked")
        self.assertFalse(lock_status(KEY, lock_dir=self.locks)["locked"])

    def test_other_owner_missing_owner_and_no_lock_are_refused(self):
        self.lease(owner="agent-b")
        self.assert_refused(self.exec("echo hi"), "owner_mismatch")
        self.assert_refused(self.exec("echo hi", owner=None), "owner_required")
        self.assert_refused(self.exec("echo hi", owner="agent-b", no_lock=True), "lease_required")

    def test_expired_lease_is_refused(self):
        self.lease(ttl_s=0.05)
        time.sleep(0.1)
        self.assert_refused(self.exec("echo hi"), "quarantined")

    def test_lease_released_between_check_and_guard_is_not_silently_reacquired(self):
        self.lease()
        real = exec_cmd._require_lease

        def _release_after(*args):
            held = real(*args)
            release_lock(KEY, owner=OWNER, lock_dir=self.locks)
            return held

        with mock.patch.object(exec_cmd, "_require_lease", _release_after):
            self.assert_refused(self.exec("echo hi"), "generation_mismatch")

    def test_renew_lease_outlives_the_original_ttl(self):
        self.lease(ttl_s=2.0)
        res = self.exec("sleep 2.5; echo done", renew_lease=True)
        self.assertEqual((res["status"], res["stdout"]), ("ok", "done\n"))
        self.assertGreaterEqual(res["lease_renewals"], 3)
        self.assertTrue(lock_status(KEY, lock_dir=self.locks)["locked"])

    def test_lost_lease_stops_the_command(self):
        self.lease(ttl_s=5)
        real, pid_file = exec_cmd.renew_lock, self.state / "pid"

        def _lost_once_running(*args, **kwargs):
            if pid_file.exists() and pid_file.read_text().strip():
                raise LockError("gone", reason="owner_mismatch")
            return real(*args, **kwargs)

        with mock.patch.object(exec_cmd, "renew_lock", _lost_once_running):
            res = self.exec(f"echo $$ > {self.state}/pid; sleep 30", renew_lease=True)
        self.assertEqual((res["status"], res["exit_code"], res["reason"]), ("lock_error", 4, "lease_lost"))
        self.assertLess(res["elapsed_s"], 15)
        pid = int(pid_file.read_text())
        self.assertTrue(_wait_until(lambda: not _alive(pid)))

    def test_short_lease_without_renewal_warns(self):
        self.lease(ttl_s=10)
        self.assertIn("--renew-lease", self.exec("true ")["warnings"][0])


class TimeoutTests(ExecCase):
    def test_wrapper_uses_toybox_kill_after_syntax(self):
        remote = build_remote_command(["bench", "--n", "1"], ExecOptions(timeout_s=1234567, kill_after_s=2.5), "MARK")
        self.assertIn("; timeout -k 2.5 1234567 sh -c ", remote)
        self.assertIn("; timeout -s KILL 1234567 sh -c ", remote)
        self.assertIn("bench --n 1", remote)
        self.assertEqual(shlex.split(remote)[-2].count("MARK:i:$$"), 1)

    def test_device_timeout_kills_a_sigterm_ignoring_command(self):
        self.lease()
        res = self.exec(IGNORES_TERM, timeout_s=0.5)
        self.assertEqual((res["status"], res["exit_code"]), ("timeout_killed", EXIT_TIMEOUT_KILLED))
        self.assertEqual((res["timed_out_by"], res["remote_exit_code"]), ("device", 137))
        self.assertEqual(res["stdout"], "started\n")
        self.assertLess(res["elapsed_s"], 3)

    def test_falls_back_when_kill_after_or_timeout_is_unsupported(self):
        self.lease()
        self.flag("no-k")
        res = self.exec(IGNORES_TERM, timeout_s=0.5)
        self.assertEqual((res["status"], res["device_timeout"], res["timed_out_by"]),
                         ("timeout_killed", "kill_only", "device"))
        self.flag("no-s")
        self.assertEqual(self.exec("echo fine")["device_timeout"], "unavailable")

    def test_host_deadline_kills_a_sigterm_ignoring_adb_within_a_second(self):
        self.lease()
        self.adb.adb = str(_script(self.root / "stuck-adb", f"#!/bin/sh\n{IGNORES_TERM}\n"))
        t0 = time.monotonic()
        res = self.exec("anything", timeout_s=0.2, host_grace_s=0.1, cleanup_timeout_s=0.2)
        self.assertEqual((res["status"], res["timed_out_by"]), ("timeout_killed", "host"))
        self.assertLess(res["elapsed_s"], 1.0)
        self.assertLess(time.monotonic() - t0, 2.0)

    def test_remote_process_orphaned_by_host_kill_is_cleaned_up(self):
        self.lease()
        res = self.exec(f"echo $$ > {self.state}/pid; {IGNORES_TERM}", timeout_s=1.5, host_grace_s=0, kill_after_s=20)
        self.assertEqual((res["status"], res["remote_cleanup"]), ("timeout_killed", "cleaned"))
        pid = int((self.state / "pid").read_text())
        self.assertTrue(_wait_until(lambda: not _alive(pid)))

    def test_sigterm_to_the_cli_kills_the_command(self):
        self.lease()
        code = textwrap.dedent(f"""
            from phonelab.adb import Adb
            from phonelab.exec_cmd import run_exec
            adb = Adb(serial={SERIAL!r}, adb={self.adb.adb!r})
            adb.lock_key = {KEY!r}
            run_exec(adb, ["echo $$ > {self.state}/pid; {IGNORES_TERM}"], owner={OWNER!r}, lock_dir={str(self.locks)!r})
        """)
        proc = subprocess.Popen([sys.executable, "-c", code], cwd=REPO_ROOT, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.kill)
        pid_file = self.state / "pid"
        self.assertTrue(_wait_until(lambda: pid_file.exists() and pid_file.read_text().strip(), 10))
        pid = int(pid_file.read_text())
        proc.send_signal(signal.SIGTERM)
        self.assertNotEqual(proc.wait(10), 0)
        self.assertTrue(_wait_until(lambda: not _alive(pid)))


class OrphanTests(ExecCase):
    """No aborted run may leave a process behind on the device, whatever process group it moved to."""

    def nested(self) -> str:
        """The command's child ignores SIGTERM in a group of its own, as a nested `timeout` arranges."""
        child = f"echo $$ > {self.state}/pid; {IGNORES_TERM}"
        return f"timeout 60 sh -c {shlex.quote(child)} >/dev/null 2>&1 & sleep 60"

    def device_pid(self) -> int:
        pid_file = self.state / "pid"
        self.assertTrue(_wait_until(lambda: pid_file.exists() and pid_file.read_text().strip(), 10))
        return int(pid_file.read_text())

    def assert_gone(self, pid: int):
        self.assertTrue(_wait_until(lambda: not _alive(pid)), "orphaned on the device")

    def start_cli(self, command: str, **limits) -> subprocess.Popen:
        """Run `run_exec` in a process of its own, so it can be signalled."""
        code = textwrap.dedent(f"""
            from phonelab.adb import Adb
            from phonelab.exec_cmd import ExecOptions, run_exec
            adb = Adb(serial={SERIAL!r}, adb={self.adb.adb!r})
            adb.lock_key = {KEY!r}
            run_exec(adb, [{command!r}], owner={OWNER!r}, options=ExecOptions(**{limits!r}), lock_dir={str(self.locks)!r})
        """)
        proc = subprocess.Popen([sys.executable, "-c", code], cwd=REPO_ROOT, stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def test_timeout_kills_nested_process_groups(self):
        self.lease()
        for generation in ("android14", "android13"):
            self.flag(generation)
            for side, limits in {"device": {}, "host": {"host_grace_s": 0, "kill_after_s": 20}}.items():
                with self.subTest(generation, side=side):
                    (self.state / "pid").unlink(missing_ok=True)
                    res = self.exec(self.nested(), timeout_s=1.5, **limits)
                    self.assertEqual((res["status"], res["remote_cleanup"]), ("timeout_killed", "cleaned"))
                    self.assert_gone(self.device_pid())

    def test_sigterm_kills_nested_process_groups(self):
        self.lease()
        proc = self.start_cli(self.nested())
        pid = self.device_pid()
        proc.send_signal(signal.SIGTERM)
        self.assertNotEqual(proc.wait(10), 0)
        self.assertIn("remote_cleanup=cleaned", proc.stderr.read())
        self.assert_gone(pid)

    def test_a_signal_that_the_caller_ignores_does_not_abort(self):
        self.lease()
        ignored = signal.signal(signal.SIGHUP, signal.SIG_IGN)  # what `nohup` does; the child inherits it
        self.addCleanup(signal.signal, signal.SIGHUP, ignored)
        proc = self.start_cli(f"echo $$ > {self.state}/pid; sleep 1; echo done > {self.state}/result")
        self.device_pid()
        proc.send_signal(signal.SIGHUP)
        self.assertEqual(proc.wait(10), 0)
        self.assertTrue((self.state / "result").exists())

    def test_repeated_signals_do_not_cut_the_cleanup_short(self):
        self.lease()
        self.flag("slow_cleanup")
        proc = self.start_cli(self.nested())
        pid = self.device_pid()
        proc.send_signal(signal.SIGTERM)
        self.assertTrue(_wait_until(lambda: "for n in " in self.calls()))
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            proc.send_signal(sig)
        self.assertNotEqual(proc.wait(10), 0)
        self.assert_gone(pid)

    def test_interrupt_between_a_timeout_and_its_cleanup(self):
        self.lease()
        with (
            mock.patch.object(exec_cmd, "_probe_once", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.exec(self.nested(), timeout_s=1.5, host_grace_s=0, kill_after_s=20, probe_interval_s=60)
        self.assert_gone(self.device_pid())

    def test_signal_before_the_host_knows_the_pids(self):
        self.lease()
        self.flag("slow_link")
        proc = self.start_cli(self.nested())
        pid = self.device_pid()
        proc.send_signal(signal.SIGTERM)
        self.assertNotEqual(proc.wait(10), 0)
        self.assert_gone(pid)

    def test_command_is_cleaned_up_when_only_the_adb_client_is_killed(self):
        self.lease()
        self.flag("client_dies")
        res = self.exec(self.nested())
        self.assertEqual((res["status"], res["remote_exit_code"], res["remote_cleanup"]), ("nonzero", None, "cleaned"))
        self.assert_gone(self.device_pid())

    def test_lost_connection_keeps_the_time_limit_and_leaves_nothing(self):
        """No host is left to clean up, so the device has to do it."""
        remote = build_remote_command([self.nested()], ExecOptions(timeout_s=2.0, kill_after_s=0.2), "phonelab-exec-x")
        client = subprocess.Popen([*self.adb._prefix(), "shell", remote], start_new_session=True,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        pid = self.device_pid()
        os.killpg(client.pid, signal.SIGKILL)
        client.wait()
        self.assertTrue(_wait_until(lambda: not _alive(pid), 6), "orphaned on the device without a time limit")

    def test_normal_exit_leaves_background_processes_alone(self):
        self.lease()
        # Not mksh's own `sleep`: it would keep the output open, and adb waits for that.
        res = self.exec(f"/bin/sleep 60 >/dev/null 2>&1 & echo $! > {self.state}/pid")
        self.assertEqual((res["status"], res["remote_cleanup"]), ("ok", None))
        self.assertTrue(_alive(self.device_pid()))


class WatchdogTests(ExecCase):
    FAST = {"probe_interval_s": 0.1, "probe_timeout_s": 0.5, "probe_failures": 2, "timeout_s": 600.0}

    def test_consecutive_probe_timeouts_abort_long_before_the_timeout(self):
        self.lease()
        self.flag("hung")
        res = self.exec("sleep 60", capture_faults=True, **self.FAST)
        self.assertEqual((res["status"], res["exit_code"]), ("device_hung", EXIT_DEVICE_HUNG))
        self.assertEqual(res["probe_failures"], 2)
        self.assertLess(res["elapsed_s"], 3)
        self.assertEqual(res["remote_cleanup"], "device_unresponsive")
        self.assertFalse(res["faults"]["captured"])
        self.assertIsNone(res["recovery"])
        self.assertNotIn("logcat", self.calls())

    def test_failed_probes_count_like_timeouts(self):
        self.lease()
        self.flag("offline")
        self.assertEqual(self.exec("sleep 60", **self.FAST)["status"], "device_hung")

    def test_a_successful_probe_resets_the_count(self):
        self.lease()
        answers = iter([False, True, False, True, False, True])
        with mock.patch.object(exec_cmd, "_probe_once", lambda *a, **k: next(answers, True)):
            res = self.exec("sleep 1; echo done", **{**self.FAST, "probe_interval_s": 0.05})
        self.assertEqual((res["status"], res["stdout"]), ("ok", "done\n"))

    def test_zero_interval_disables_probing(self):
        self.lease()
        self.flag("hung")
        self.assertEqual(self.exec("sleep 0.3")["status"], "ok")
        self.assertNotIn("shell true", self.calls().splitlines())

    def test_stall_timeout_needs_silence_and_an_answering_device(self):
        self.lease()
        res = self.exec("echo begin; sleep 60", stall_timeout_s=1.5, **{**self.FAST, "probe_timeout_s": 10.0})
        self.assertEqual((res["status"], res["exit_code"]), ("stall_timeout", EXIT_STALL_TIMEOUT))
        self.assertEqual((res["stdout"], res["remote_cleanup"]), ("begin\n", "cleaned"))
        chatty = self.exec("for i in 1 2 3 4 5 6; do echo $i; sleep 0.3; done", stall_timeout_s=1.5)
        self.assertEqual(chatty["status"], "ok")

    def test_host_timeout_or_stall_on_a_dead_device_is_reported_as_hung(self):
        self.lease()
        self.flag("hung")
        for limits in ({"timeout_s": 0.3, "host_grace_s": 0.0}, {"stall_timeout_s": 0.3}):
            res = self.exec("sleep 60", probe_interval_s=60, **limits)
            self.assertEqual((res["status"], res["probe_failures"]), ("device_hung", 2))


class FaultCaptureTests(ExecCase):
    def test_timeout_adds_a_redacted_snapshot_and_success_does_not(self):
        self.lease()
        self.flag("logcat", f"12-22 01:00:00.000  10  10 F libc: Fatal signal 11 (SIGSEGV) on {SERIAL}\n")
        res = self.exec("sleep 30", timeout_s=0.3, capture_faults=True)
        self.assertEqual(res["status"], "timeout_killed")
        self.assertTrue(res["faults"]["captured"])
        self.assertFalse(res["faults"]["baseline"])
        self.assertEqual(res["faults"]["source_verdicts"]["logcat"], "fault")
        self.assertNotIn(SERIAL, json.dumps(res))
        self.assertIsNone(self.exec("exit 1", capture_faults=True)["faults"])

    def test_a_hanging_fault_source_ends_the_capture(self):
        self.lease()
        self.flag("logcat_hangs")
        t0 = time.monotonic()
        res = self.exec("sleep 30", timeout_s=0.3, capture_faults=True, faults_budget_s=0.4)
        self.assertFalse(res["faults"].get("complete", False))
        self.assertLess(time.monotonic() - t0, 5)


class RoleGateTests(ExecCase):
    """Holding a lease is not enough: the exact serial must be listed as role 'lab'."""

    def assert_denied(self, recover_reboot: bool = False):
        limits = {"recover_reboot": True, "probe_interval_s": 60} if recover_reboot else {}
        res = self.exec("reboot", **limits)
        self.assertEqual((res["status"], res["exit_code"]), ("role_denied", EXIT_ROLE_DENIED))
        self.assertEqual((res["ok"], res["reason"], res["retryable"]), (False, "role_forbidden", False))
        self.assertTrue(RESULT_KEYS <= set(res))
        self.assertEqual((res["recovery"] or {}).get("outcome"), "denied" if recover_reboot else None)
        self.assertNotIn(SERIAL, json.dumps(res))
        self.assertEqual(self.calls(), "", "nothing may reach a device that is not role 'lab'")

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
            for recover_reboot in (False, True):
                with self.subTest(name, recover_reboot=recover_reboot):
                    self.assert_denied(recover_reboot)
        self.pool.write_text("{not json", encoding="utf-8")
        self.assert_denied()
        self.pool.unlink()
        self.assert_denied()

    def test_role_is_checked_before_the_lease(self):
        self.write_pool("personal")
        self.assert_denied()

    def test_lab_device_may_run_any_command_without_recover_reboot(self):
        self.lease()
        res = self.exec("echo ran")
        self.assertEqual((res["status"], res["stdout"], res["recovery"]), ("ok", "ran\n", None))


class RecoveryTests(ExecCase):
    HUNG = {**WatchdogTests.FAST, "recover_reboot": True}

    def test_lab_device_reboots_and_waits_for_the_new_boot(self):
        self.lease()
        self.flag("hung")
        self.flag("boot", "1\n0.00 0.00\n")
        res = self.exec("sleep 60", **self.HUNG)
        self.assertEqual((res["status"], res["exit_code"]), ("device_hung", EXIT_DEVICE_HUNG))
        self.assertEqual(res["recovery"]["outcome"], "recovered")
        self.assertTrue(self.rebooted())

    def test_boot_completed_from_the_old_boot_is_not_a_recovery(self):
        self.lease()
        self.flag("hung")
        self.flag("boot", "1\n86400.00 0.00\n")
        res = self.exec("sleep 60", **{**self.HUNG, "boot_timeout_s": 0.2, "reboot_timeout_s": 0.5})
        self.assertEqual(res["recovery"]["outcome"], "boot_timeout")

    def test_failed_reboot_request_is_reported(self):
        self.lease()
        self.flag("hung")
        self.flag("reboot_fails")
        self.assertEqual(self.exec("sleep 60", **self.HUNG)["recovery"]["outcome"], "reboot_failed")

    def test_no_reboot_without_opt_in_or_without_a_hang(self):
        self.lease()
        self.assertEqual(self.exec("true ", recover_reboot=True, probe_interval_s=60)["recovery"]["outcome"], "not_needed")
        res = self.exec("sleep 30", timeout_s=0.3, recover_reboot=True, probe_interval_s=60)
        self.assertEqual((res["status"], res["recovery"]["outcome"]), ("timeout_killed", "not_needed"))
        self.flag("hung")
        self.exec("sleep 60", **WatchdogTests.FAST)
        self.assertFalse(self.rebooted())

    def test_role_and_lease_are_checked_again_right_before_the_reboot(self):
        self.lease()
        self.flag("hung")
        with mock.patch.object(exec_cmd, "_role_denial", side_effect=[None, "role changed"]):
            self.assertEqual(self.exec("sleep 60", **self.HUNG)["recovery"]["outcome"], "denied")
        with mock.patch.object(exec_cmd._Lease, "still_held", return_value=False):
            self.assertEqual(self.exec("sleep 60", **self.HUNG)["recovery"]["outcome"], "denied")
        self.assertFalse(self.rebooted())


class CliTests(ExecCase):
    def cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("phonelab.__main__._resolve_adb", return_value=self.adb) as self.resolve,
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = cli_main(["exec", "--lock-dir", str(self.locks), *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_json_and_text_output(self):
        self.lease()
        rc, out, _err = self.cli("--lock-owner", OWNER, "--json", "--", "echo", "--json", "ANDROID_SERIAL=\"abc\"")
        res = json.loads(out)
        self.assertEqual((rc, res["status"]), (0, "ok"))
        self.assertTrue(res["stdout"].startswith("--json ANDROID_SERIAL="))
        self.assertNotIn("abc", res["stdout"])
        rc, out, err = self.cli("--owner", OWNER, "--", f"echo {SERIAL}; exit 9")
        self.assertEqual((rc, out), (9, "<serial>\n"))
        self.assertIn("status=nonzero exit=9", err)
        self.assertNotIn(SERIAL, err)

    def test_lock_error_exit_code(self):
        rc, out, _ = self.cli("--lock-owner", OWNER, "--json", "--", "true")
        self.assertEqual((rc, json.loads(out)["status"]), (EXIT_LOCK_ERROR, "lock_error"))

    def assert_cli_denied(self, *selector: str, resolved: bool = False):
        rc, out, _ = self.cli("--lock-owner", OWNER, "--json", *selector, "--", "reboot")
        res = json.loads(out)
        self.assertEqual((rc, res["status"], res["reason"]), (EXIT_ROLE_DENIED, "role_denied", "role_forbidden"))
        self.assertTrue(RESULT_KEYS <= set(res))
        self.assertNotIn(SERIAL, out)
        self.assertEqual(self.resolve.called, resolved, "adb device resolution")
        self.assertEqual(self.calls(), "")

    def test_personal_device_is_refused_before_adb_is_started(self):
        self.lease()
        lab = {"alias": "other-lab", "role": "lab", "serial": OTHER_SERIAL}
        personal = {"alias": "yogi", "codename": KEY, "role": "personal", "serial": SERIAL}
        self.pool.write_text(json.dumps({"devices": [lab, personal]}), encoding="utf-8")
        self.assert_cli_denied("--device", "yogi")
        self.assert_cli_denied("--serial", SERIAL)
        self.assert_cli_denied("--serial", "SYNTH_UNLISTED")
        with mock.patch.dict(os.environ, {"ANDROID_SERIAL": SERIAL}):
            self.assert_cli_denied()
        # Without a decisive selector the exact serial is known only after resolution.
        self.assert_cli_denied(resolved=True)
        self.assert_cli_denied("--device", "other-lab", resolved=True)
        rc, out, err = self.cli("--lock-owner", OWNER, "--device", "yogi", "--", "reboot")
        self.assertEqual((rc, out), (EXIT_ROLE_DENIED, ""))
        self.assertIn("status=role_denied exit=3", err)

    def test_pool_without_a_lab_device_is_refused_before_adb_is_started(self):
        self.lease()
        self.write_pool("personal")
        self.assert_cli_denied()
        self.pool.write_text("{not json", encoding="utf-8")
        self.assert_cli_denied()
        self.pool.unlink()
        self.assert_cli_denied()
        self.assert_cli_denied("--device", KEY)

    def test_lab_device_runs_by_alias_or_serial(self):
        self.lease()
        for selector in (("--device", KEY), ("--serial", SERIAL)):
            self.assertEqual(self.cli("--lock-owner", OWNER, *selector, "--", "echo ran")[:2], (0, "ran\n"))

    def test_usage_errors_exit_2_without_touching_a_device(self):
        nan_or_zero = (["--timeout", "0"], ["--timeout", "nan"], ["--kill-after", "0"], ["--host-grace", "-1"],
                       ["--probe-timeout", "0"], ["--probe-failures", "0"], ["--stall-timeout", "inf"])
        for flags in nan_or_zero:
            self.assertEqual(self.cli("--lock-owner", OWNER, *flags, "--", "true")[0], 2, flags)
        self.assertEqual(self.cli("--lock-owner", OWNER, "--")[0], 2)
        self.assertEqual(self.cli("--lock-owner", OWNER, "--recover-reboot", "--probe-interval", "0", "--", "true")[0], 2)
        self.assertEqual(self.calls(), "")

    def test_fault_capture_defaults_on_and_can_be_disabled(self):
        parser = build_parser()
        for flags, expected in (([], True), (["--capture-faults"], True), (["--no-capture-faults"], False)):
            self.assertIs(parser.parse_args(["exec", *flags, "--", "true"]).capture_faults, expected)

    def test_exit_codes_are_distinct_documented_and_in_parity(self):
        self.assertEqual(verify_typed_spec_parity(build_parser()), [])
        codes = [str(code) for code in STATUS_EXIT_CODES.values()]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertTrue(set(codes) <= set(EXIT_CODES))
        self.assertTrue(set(codes) <= set(TYPED_SPECS_BY_PATH[("exec",)].exit_codes))
        for status, code in STATUS_EXIT_CODES.items():
            if code >= 30:
                self.assertRegex(EXIT_CODES[str(code)], re.escape(status))


if __name__ == "__main__":
    unittest.main()
