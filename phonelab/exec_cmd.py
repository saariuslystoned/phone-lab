"""`phonelab exec`: leased, watchdog-protected device shell command that can never block forever.

Three independent limits bound every run:

1. Device side: toybox `timeout -k <kill_after> <timeout>` sends SIGTERM, then SIGKILL.
2. Host side: a wall-clock deadline (`timeout + host_grace`) kills the host adb process group.
3. Side channel: a second bounded `true` shell probes adbd while the command runs, so a wedged
   GPU driver or adbd is reported as `device_hung` long before the timeout expires.

Every follow-up (remote cleanup, fault snapshot, opt-in reboot) has its own time budget.

An aborted run (timeout, stall, lost lease, signal) leaves nothing behind: adbd opens a session of its own for
each shell, and the cleanup kills every process group in it. Out of its reach is only what the command moved to
another session, with `setsid` or through the daemon behind `su`. A command that ends normally may leave
background processes running.

The command is arbitrary, so the whole subcommand is lab-only: the exact serial must be listed as role
'lab' in the pool config, checked before the lease and before anything reaches the device.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from .adb import AdbError
from .devices import assert_lab_device, load_pool_config, resolve_pool_entry
from .faults import capture_fault_snapshot
from .handoff import OwnerHandoff
from .lock import (
    LockError,
    _terminate_and_confirm_quiescence,
    device_guard,
    device_lock_key,
    lock_status,
    renew_lock,
)
from .registry import build_result_envelope, note_invocation_outcome
from .vitals import redact_obj

STATUS_OK = "ok"
STATUS_NONZERO = "nonzero"
STATUS_TIMEOUT_KILLED = "timeout_killed"
STATUS_STALL_TIMEOUT = "stall_timeout"
STATUS_DEVICE_HUNG = "device_hung"
STATUS_LOCK_ERROR = "lock_error"
STATUS_ROLE_DENIED = "role_denied"

EXIT_ROLE_DENIED = 3
EXIT_LOCK_ERROR = 4
EXIT_TIMEOUT_KILLED = 30
EXIT_STALL_TIMEOUT = 31
EXIT_DEVICE_HUNG = 32

# `ok` and `nonzero` pass the device command's own exit code through instead.
STATUS_EXIT_CODES: dict[str, int] = {
    STATUS_ROLE_DENIED: EXIT_ROLE_DENIED,
    STATUS_LOCK_ERROR: EXIT_LOCK_ERROR,
    STATUS_TIMEOUT_KILLED: EXIT_TIMEOUT_KILLED,
    STATUS_STALL_TIMEOUT: EXIT_STALL_TIMEOUT,
    STATUS_DEVICE_HUNG: EXIT_DEVICE_HUNG,
}

# toybox/GNU report 124 (SIGTERM) or 137 (SIGKILL); toybox before 0.8 reports the child's 143/137.
_DEVICE_TIMEOUT_CODES = frozenset({124, 137, 143})
_STREAM_KEEP_BYTES = 1024 * 1024
_POLL_S = 0.02
_MAX_FAULT_ITEMS = 20

# When the connection is lost, adbd hangs up only the first process of the session. That is this shell, and a
# shell runs a trap once its foreground command ends: `timeout` still enforces the limit, then all the rest goes.
_HANGUP_TRAP = (
    "trap 'exec 2>/dev/null; for p in $(ps -s $$ -o pgid=); do [ $p = $$ ] || kill -9 -$p; done; "
    "kill -9 -$$' HUP; "
)


@dataclass(frozen=True)
class ExecOptions:
    """Limits for one run. The second group is fixed for CLI callers and shortened in tests."""

    timeout_s: float = 120.0
    kill_after_s: float = 5.0
    host_grace_s: float = 15.0
    probe_interval_s: float = 15.0
    probe_timeout_s: float = 5.0
    probe_failures: int = 2
    stall_timeout_s: float = 0.0
    renew_lease: bool = False
    capture_faults: bool = True
    recover_reboot: bool = False

    term_grace_s: float = 0.25
    cleanup_timeout_s: float = 8.0
    faults_budget_s: float = 30.0
    reboot_timeout_s: float = 15.0
    boot_timeout_s: float = 180.0
    boot_poll_s: float = 2.0

    def validate(self) -> None:
        """Raise `ValueError` for limits that would disable a deadline."""
        for flag, value in (
            ("--timeout", self.timeout_s),
            ("--kill-after", self.kill_after_s),
            ("--probe-timeout", self.probe_timeout_s),
        ):
            # `timeout 0` means "no limit" on the device, so zero must never get through.
            if not math.isfinite(value) or value < 0.001:
                raise ValueError(f"{flag} must be a positive number of seconds")
        for flag, value in (
            ("--host-grace", self.host_grace_s),
            ("--probe-interval", self.probe_interval_s),
            ("--stall-timeout", self.stall_timeout_s),
        ):
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{flag} must be zero or a positive number of seconds")
        if self.probe_failures < 1:
            raise ValueError("--probe-failures must be at least 1")
        if self.recover_reboot and self.probe_interval_s == 0:
            raise ValueError("--recover-reboot needs liveness probes; --probe-interval must not be 0")


def options_from_args(args: argparse.Namespace) -> ExecOptions:
    return ExecOptions(
        timeout_s=args.timeout,
        kill_after_s=args.kill_after,
        host_grace_s=args.host_grace,
        probe_interval_s=args.probe_interval,
        probe_timeout_s=args.probe_timeout,
        probe_failures=args.probe_failures,
        stall_timeout_s=args.stall_timeout,
        renew_lease=args.renew_lease,
        capture_faults=args.capture_faults,
        recover_reboot=args.recover_reboot,
    )


def command_from_args(args: argparse.Namespace) -> list[str]:
    raw = list(getattr(args, "exec_cmd", None) or [])
    return raw[1:] if raw[:1] == ["--"] else raw


def usage_error(args: argparse.Namespace) -> str | None:
    """Return a usage message, or None. Runs before any device is contacted."""
    if not any(part.strip() for part in command_from_args(args)):
        return "exec requires a device command after `--`"
    try:
        options_from_args(args).validate()
    except ValueError as exc:
        return str(exc)
    return None


# ---------------------------------------------------------------------------
# Remote command
# ---------------------------------------------------------------------------


def _duration(seconds: float) -> str:
    """Plain decimal seconds (never exponent notation) for toybox `timeout`."""
    return f"{seconds:.3f}".rstrip("0").rstrip(".")


def device_script(command: Sequence[str]) -> str:
    """One argument is a device shell script; several arguments are one argv, quoted verbatim."""
    parts = [str(part) for part in command]
    return parts[0] if len(parts) == 1 else shlex.join(parts)


def build_remote_command(command: Sequence[str], options: ExecOptions, marker: str) -> str:
    """Wrap `command` in the strongest `timeout` the device supports.

    `-k` is probed on the device in the same round trip. Without it the wrapper sends SIGKILL straight
    away, so a process that ignores SIGTERM still dies. With no usable `timeout`, the host deadline and
    the remote cleanup remain.

    The outer shell and the command's own shell each announce their pid on stderr because newer toybox
    runs the command in its own process group, and older toybox keeps the caller's. The outer shell stays
    around for the hangup trap, except without a usable `timeout`, when a hangup has to end the command itself.
    """
    limit = _duration(options.timeout_s)
    kill_after = _duration(options.kill_after_s)
    inner = shlex.quote(f'echo "{marker}:i:$$" >&2\n{device_script(command)}')
    return (
        f"{_HANGUP_TRAP}if timeout -k 1 2 true >/dev/null 2>&1; then "
        f'echo "{marker}:o:$$:kill_after" >&2; timeout -k {kill_after} {limit} sh -c {inner}; '
        "elif timeout -s KILL 2 true >/dev/null 2>&1; then "
        f'echo "{marker}:o:$$:kill_only" >&2; timeout -s KILL {limit} sh -c {inner}; '
        f'else echo "{marker}:o:$$:unavailable" >&2; exec sh -c {inner}; fi'
    )


# ---------------------------------------------------------------------------
# Bounded host processes
# ---------------------------------------------------------------------------


class _StreamBuffer:
    """Keep the head and tail of a stream; the tail matters most after a hang."""

    def __init__(self, keep: int) -> None:
        self._keep = keep
        self._head = bytearray()
        self._tail = bytearray()
        self._truncated = False
        self._lock = threading.Lock()

    def append(self, chunk: bytes) -> None:
        with self._lock:
            room = self._keep - len(self._head)
            if room > 0:
                self._head += chunk[:room]
                chunk = chunk[room:]
            self._tail += chunk
            if len(self._tail) > 2 * self._keep:
                cut = len(self._tail) - self._keep
                del self._tail[:cut]
                self._truncated = True

    def read(self) -> tuple[bytes, bool]:
        with self._lock:
            if not self._truncated:
                return bytes(self._head + self._tail), False
            # Cut at line ends: a serial split by the gap would no longer match the redaction rules.
            head, newline, _rest = self._head.rpartition(b"\n")
            _rest, tail_newline, tail = self._tail.partition(b"\n")
            note = b"[... output omitted ...]\n"
            return bytes((head + newline if newline else b"") + note + (tail if tail_newline else b"")), True


class _HostProcess:
    """A host process in its own group whose output is drained by daemon threads."""

    def __init__(self, argv: Sequence[str]) -> None:
        try:
            self.proc = subprocess.Popen(
                list(argv),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                bufsize=0,
            )
        except OSError as exc:
            raise AdbError(f"could not start adb: {exc.strerror}") from None
        self.started = self.last_output = time.monotonic()
        self.stdout = _StreamBuffer(_STREAM_KEEP_BYTES)
        self.stderr = _StreamBuffer(_STREAM_KEEP_BYTES)
        self._threads = [
            threading.Thread(target=self._pump, args=pair, daemon=True)
            for pair in ((self.proc.stdout, self.stdout), (self.proc.stderr, self.stderr))
        ]
        for thread in self._threads:
            thread.start()

    def _pump(self, stream: Any, buffer: _StreamBuffer) -> None:
        with stream:
            while chunk := stream.read(65536):
                buffer.append(chunk)
                self.last_output = time.monotonic()

    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def drain(self, timeout_s: float = 1.0) -> None:
        """Collect remaining output; kill any straggler that still holds the pipes."""
        deadline = time.monotonic() + timeout_s
        for thread in self._threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        if any(thread.is_alive() for thread in self._threads):
            with contextlib.suppress(OSError):
                os.killpg(self.proc.pid, signal.SIGKILL)
            for thread in self._threads:
                thread.join(0.2)

    def kill(self, term_grace_s: float) -> bool:
        """SIGTERM, short grace, SIGKILL for the whole group. Always returns within a few seconds."""
        gone = _terminate_and_confirm_quiescence(self.proc, self.proc.pid, grace_s=term_grace_s)
        self.drain(0.5)
        return gone


def _bounded_run(
    argv: Sequence[str],
    timeout_s: float,
    *,
    cancel: threading.Event | None = None,
) -> tuple[int | None, str]:
    """Run `argv` with a hard limit. Returns `(None, stdout)` on timeout or cancellation."""
    host = _HostProcess(argv)
    try:
        while host.proc.poll() is None:
            if host.elapsed() >= timeout_s or (cancel is not None and cancel.is_set()):
                host.kill(0.05)
                return None, host.stdout.read()[0].decode("utf-8", "replace")
            time.sleep(_POLL_S)
    except BaseException:
        host.kill(0.05)
        raise
    host.drain()
    return host.proc.returncode, host.stdout.read()[0].decode("utf-8", "replace")


class _BudgetedAdb:
    """`Adb` view for fault capture: one shared time budget, and one timeout ends it."""

    def __init__(self, adb: Any, budget_s: float) -> None:
        self._adb = adb
        self._deadline = time.monotonic() + budget_s
        self.exhausted = False

    def redact(self, text: str) -> str:
        return self._adb.redact(text)

    def shell(self, *args: str, timeout: float = 15) -> str:
        remaining = self._deadline - time.monotonic()
        if self.exhausted or remaining <= 0:
            self.exhausted = True
            raise AdbError("fault capture budget exhausted")
        code, out = _bounded_run([*self._adb._prefix(), "shell", *args], min(timeout, remaining))
        if code is None:
            self.exhausted = True
            raise AdbError("fault capture timed out")
        if code:
            raise AdbError(f"fault source failed (exit {code})")
        return out


# ---------------------------------------------------------------------------
# Watchdog threads
# ---------------------------------------------------------------------------


def _probe_once(adb: Any, options: ExecOptions, cancel: threading.Event | None = None) -> bool:
    """Side-channel liveness: does adbd still start a trivial shell in time?"""
    code, _out = _bounded_run([*adb._prefix(), "shell", "true"], options.probe_timeout_s, cancel=cancel)
    return code == 0


class _LivenessProbe(threading.Thread):
    """Sets `hung` after N consecutive failed probes."""

    def __init__(self, adb: Any, options: ExecOptions) -> None:
        super().__init__(daemon=True, name="phonelab-exec-probe")
        self._adb = adb
        self._options = options
        self._stop_event = threading.Event()
        self.hung = threading.Event()
        self.consecutive_failures = 0

    def run(self) -> None:
        next_at = time.monotonic() + self._options.probe_interval_s
        while not self._stop_event.wait(max(0.0, next_at - time.monotonic())):
            next_at = time.monotonic() + self._options.probe_interval_s
            try:
                alive = _probe_once(self._adb, self._options, cancel=self._stop_event)
            except AdbError:
                alive = False
            if self._stop_event.is_set():
                return
            self.consecutive_failures = 0 if alive else self.consecutive_failures + 1
            if self.consecutive_failures >= self._options.probe_failures:
                self.hung.set()
                return

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(3.0)


@dataclass(frozen=True)
class _Lease:
    """The caller's pre-existing lease, pinned to its generation."""

    key: str
    owner: str
    lock_dir: str | Path | None
    generation: int | None
    ttl_s: float
    expires_at: float | None

    def still_held(self) -> bool:
        try:
            state = lock_status(self.key, lock_dir=self.lock_dir)
        except (LockError, OSError):
            return False
        record = state["lock"] or {}
        return bool(
            state["locked"]
            and not state["quarantined"]
            and record.get("owner") == self.owner
            and record.get("generation") == self.generation
        )

    def renew(self) -> None:
        renew_lock(
            self.key,
            owner=self.owner,
            ttl_s=self.ttl_s,
            lock_dir=self.lock_dir,
            generation=self.generation,
        )


class _LeaseRenewer(threading.Thread):
    """Extends the lease by its original TTL. Any refusal means the lease is lost."""

    def __init__(self, lease: _Lease) -> None:
        super().__init__(daemon=True, name="phonelab-exec-renew")
        self._lease = lease
        self._interval_s = max(0.05, min(lease.ttl_s / 3.0, 60.0))
        self._stop_event = threading.Event()
        self.lost = threading.Event()
        self.renewals = 0

    def renew_now(self) -> None:
        self._lease.renew()
        self.renewals += 1

    def run(self) -> None:
        while not self._stop_event.wait(self._interval_s):
            try:
                self.renew_now()
            except LockError:
                self.lost.set()
                return
            except OSError:
                continue  # transient host I/O; the next tick retries well inside the TTL

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(3.0)


@contextlib.contextmanager
def _signals_as_interrupt() -> Iterator[None]:
    """Turn the first SIGINT/SIGTERM/SIGHUP into KeyboardInterrupt so an aborted caller still kills its children.

    Later ones are dropped: that cleanup is bounded, and cutting it short would leave the command running on the
    device. A signal that the caller ignores (`nohup`, a background job) stays ignored.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    interrupted = False

    def _raise(_signum: int, _frame: Any) -> None:
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise KeyboardInterrupt

    previous = {
        sig: signal.signal(sig, _raise)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        if signal.getsignal(sig) is not signal.SIG_IGN
    }
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


# ---------------------------------------------------------------------------
# Lease and role gates
# ---------------------------------------------------------------------------


def _require_lease(adb: Any, owner: str | None, lock_dir: str | Path | None, no_lock: bool, name: str) -> _Lease:
    """Fail closed unless `owner` already holds a live, unquarantined lease on this device."""
    key = device_lock_key(adb)
    acquire = "run `phonelab lock acquire --owner <owner>` first, then pass the same --lock-owner"
    if no_lock:
        raise LockError(f"{name} always requires a lease; --no-lock is refused", reason="lease_required",
                        retryable=False, next_action=acquire)
    if not owner or not owner.strip():
        raise LockError(f"{name} requires --lock-owner", reason="owner_required", retryable=False, next_action=acquire)
    state = lock_status(key, lock_dir=lock_dir)
    if state["quarantined"]:
        raise LockError(f"device {key} is quarantined ({state['quarantine_reason']})", reason="quarantined",
                        retryable=False, next_action="inspect `phonelab lock status`, then `phonelab lock reconcile`")
    record = state["lock"]
    if not state["locked"] or not record:
        raise LockError(f"device {key} is not locked", reason="not_locked", retryable=False, next_action=acquire)
    if record.get("owner") != owner:
        raise LockError(f"device {key} is locked by {record.get('owner')!r}, not {owner!r}",
                        reason="owner_mismatch", retryable=True)
    generation = record.get("generation")
    return _Lease(
        key=key,
        owner=owner,
        lock_dir=lock_dir,
        generation=generation if isinstance(generation, int) else None,
        ttl_s=float(record.get("ttl_s") or record.get("ttl_seconds") or 1800.0),
        expires_at=record.get("expires_at_epoch"),
    )


def _role_denial(serial: str | None) -> str | None:
    """Return why this exact device is refused, or None when it is an explicit lab device.

    Uses the exact-serial allowlist that guards fastboot and provisioning. Codename or model matches are
    not enough: a personal phone can share both with a lab phone.
    """
    try:
        assert_lab_device(serial, None)
    except AdbError as exc:
        return str(exc)
    return None


def _selector_denial(args: argparse.Namespace) -> str | None:
    """Refuse what the pool config alone can refuse, before adb is even started.

    None is not an authorization: `run_on_lab_device` still checks the exact serial after device resolution.
    """
    serial = args.serial or os.environ.get("ANDROID_SERIAL")
    if serial:
        return _role_denial(serial)
    try:
        config = load_pool_config()
    except AdbError as exc:
        return str(exc)
    if not any(entry.role == "lab" for entry in config.devices):
        return "no device is listed as role 'lab' in the pool config"
    if args.device:
        # An ambiguous name proves nothing here; the exact serial decides after resolution.
        with contextlib.suppress(AdbError):
            entry = resolve_pool_entry(query=args.device, pool_config=config)
            if entry is not None and entry.role != "lab":
                return f"refusing non-lab device {entry.alias!r}: explicit role 'lab' required"
    return None


def run_on_lab_device(
    adb: Any,
    name: str,
    body: Callable[[_Lease], dict[str, Any]],
    *,
    role_denied: Callable[[str], dict[str, Any]],
    lock_error: Callable[[LockError], dict[str, Any]],
    owner: str | None,
    lock_dir: str | Path | None,
    no_lock: bool,
) -> dict[str, Any]:
    """The one way to a device for `exec` and `push`: its exact lab role, then the caller's own live lease.

    Nothing reaches the device before both hold. Returns the redacted result of `body` or of the refusal.
    """
    if denial := _role_denial(adb.serial):
        return redact_obj(role_denied(denial), adb)
    try:
        lease = _require_lease(adb, owner, lock_dir, no_lock, name)
        # The lease owner may be here to manage its own workload, so busy processes do not block it.
        with device_guard(
            adb, owner=lease.owner, lock_dir=lock_dir, command=name, check_busy=False
        ) as held:
            if (held or {}).get("generation") != lease.generation:
                raise LockError(f"the lease changed before {name} started", reason="generation_mismatch", retryable=True)
            with _signals_as_interrupt():
                result = body(lease)
    except LockError as exc:
        result = lock_error(exc)
    except OwnerHandoff as exc:
        result = lock_error(LockError(str(exc), reason="unresolved_journal", retryable=False))
    return redact_obj(result, adb)


@contextlib.contextmanager
def _watchdogs(
    adb: Any, lease: _Lease, options: ExecOptions
) -> Iterator[tuple[_LeaseRenewer, _LivenessProbe, list[str]]]:
    """Yield the lease renewer (running if asked for), a probe for the caller to start, and lease warnings."""
    warnings: list[str] = []
    renewer = _LeaseRenewer(lease)
    if options.renew_lease:
        renewer.renew_now()
        renewer.start()
    elif lease.expires_at is not None and lease.expires_at - time.time() < options.timeout_s + options.host_grace_s:
        warnings.append("the lease can expire before --timeout; pass --renew-lease or renew it first")

    probe = _LivenessProbe(adb, options)
    try:
        yield renewer, probe, warnings
    finally:
        probe.stop()
        renewer.stop()


# ---------------------------------------------------------------------------
# Failure follow-ups
# ---------------------------------------------------------------------------


def _split_handshake(raw: bytes, marker: str) -> tuple[bytes, list[int], str | None]:
    """Remove the pid announcements; return `(clean, pids, device_timeout_mode)`."""
    pids: list[int] = []
    mode: str | None = None
    pattern = re.compile(re.escape(marker.encode()) + rb":([io]):(\d+)(?::(\w+))?\r?\n")
    for match in pattern.finditer(raw):
        pids.append(int(match[2]))
        if match[3]:
            mode = match[3].decode()
    return pattern.sub(b"", raw), pids, mode


def _cleanup_remote(adb: Any, pids: Sequence[int], options: ExecOptions) -> str:
    """SIGKILL every process group in the command's device session and check that they are gone.

    The announced groups are not all of them: a `timeout` inside the command opens another one, for example.
    One of the pids leads the session. The kill repeats because a process can start a new group during it.
    """
    known = [str(pid) for pid in sorted(set(pids)) if pid > 1]
    if not known:
        return "not_started"
    groups = f"{' '.join(known)} $(ps -s {','.join(known)} -o pgid= 2>/dev/null)"
    script = (
        f"for n in 1 2 3; do for p in {groups}; do kill -9 -$p 2>/dev/null; done; sleep 0.1; done; "
        f"for p in {groups}; do if e=$(kill -0 -$p 2>&1); then echo alive; "
        "else case $e in *ermitted*) echo alive;; esac; fi; done; echo checked"
    )
    try:
        code, out = _bounded_run([*adb._prefix(), "shell", script], options.cleanup_timeout_s)
    except AdbError:
        return "failed"
    if code is None or "checked" not in out:
        return "failed"
    return "survivors" if "alive" in out else "cleaned"


def _summarize_faults(adb: Any, options: ExecOptions) -> dict[str, Any]:
    """Bounded post-failure snapshot. There is no baseline, so faults may predate this command."""
    budgeted = _BudgetedAdb(adb, options.faults_budget_s)
    try:
        snap = capture_fault_snapshot(budgeted)
    except Exception as exc:  # evidence is best effort and must never mask the run's own status
        return {"captured": False, "reason": f"snapshot failed: {exc}"}
    kernel, logcat, dropbox, pvr = (snap.get(name) or {} for name in ("kernel", "logcat", "dropbox", "pvr"))
    return {
        "captured": True,
        "complete": not budgeted.exhausted,
        "baseline": False,
        "source_verdicts": snap.get("source_verdicts"),
        "kernel": {
            "source": kernel.get("source"),
            "counts": kernel.get("counts"),
            "events": list(kernel.get("events") or [])[-_MAX_FAULT_ITEMS:],
        },
        "logcat": {
            "counts": logcat.get("counts"),
            "matches": list(logcat.get("matches") or [])[-_MAX_FAULT_ITEMS:],
        },
        "dropbox": {"counts": dropbox.get("counts")},
        "pvr": {name: pvr.get(name) for name in ("readable", "hwr_count", "recovery_count", "lockup_detected")},
    }


def _recover_by_reboot(adb: Any, lease: _Lease, options: ExecOptions) -> dict[str, Any]:
    """Reboot an authorized lab device and wait, bounded, for a *new* completed boot."""
    started = time.monotonic()

    def _done(outcome: str, **extra: Any) -> dict[str, Any]:
        return {
            "requested": True,
            "outcome": outcome,
            "elapsed_s": round(time.monotonic() - started, 3),
            **extra,
        }

    denial = _role_denial(adb.serial)  # re-check: the pool file may have changed since preflight
    if denial:
        return _done("denied", reason=denial)
    if not lease.still_held():
        return _done("denied", reason="lease is no longer held")

    started = time.monotonic()
    code, _out = _bounded_run([*adb._prefix(), "reboot"], options.reboot_timeout_s)
    if code:
        return _done("reboot_failed", reason=f"reboot request failed (exit {code})")
    # A timeout is not a refusal: the client also blocks while a wedged driver delays shutdown.
    request = "timeout" if code is None else "accepted"

    deadline = started + options.reboot_timeout_s + options.boot_timeout_s
    while (remaining := deadline - time.monotonic()) > 0:
        time.sleep(min(options.boot_poll_s, remaining))
        code, out = _bounded_run(
            [*adb._prefix(), "shell", "getprop sys.boot_completed; cat /proc/uptime"],
            max(0.05, min(options.probe_timeout_s, deadline - time.monotonic())),
        )
        fields = out.split()
        if code != 0 or len(fields) < 2 or fields[0] != "1":
            continue
        # The old boot also reports boot_completed=1. Only a boot younger than our request counts.
        with contextlib.suppress(ValueError):
            if float(fields[1]) < time.monotonic() - started:
                return _done("recovered", reboot_request=request)
    return _done("boot_timeout", reboot_request=request, reason="device did not finish a new boot in time")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def _result(status: str, *, exit_code: int | None = None, **fields: Any) -> dict[str, Any]:
    """Every status returns the same keys, so callers can read them without guards."""
    payload: dict[str, Any] = {
        "status": status,
        "remote_exit_code": None,
        "elapsed_s": 0.0,
        "stdout": "",
        "stderr": "",
        "stdout_truncated": False,
        "stderr_truncated": False,
        "timed_out_by": None,
        "device_timeout": None,
        "probe_failures": 0,
        "lease_renewals": 0,
        "remote_cleanup": None,
        "faults": None,
        "recovery": None,
        "warnings": [],
        "redacted": True,
    }
    payload.update(fields)
    code = STATUS_EXIT_CODES[status] if exit_code is None else exit_code
    return build_result_envelope(ok=status == STATUS_OK, exit_code=code, command="exec", **payload)


def role_denied_fields(name: str, denial: str) -> dict[str, Any]:
    return {
        "error": f"{name} refused: {denial}",
        "reason": "role_forbidden",
        "retryable": False,
        "next_action": "use policy-checked phonelab commands; only the owner may list this exact serial as "
        "role 'lab' in pool.json",
    }


def lock_error_fields(exc: LockError) -> dict[str, Any]:
    return {
        "error": str(exc),
        "reason": exc.reason,
        "retryable": bool(exc.retryable),
        "next_action": exc.next_action,
    }


def _role_denied_result(denial: str, *, recover_reboot: bool) -> dict[str, Any]:
    recovery = {"requested": True, "outcome": "denied", "reason": denial} if recover_reboot else None
    return _result(STATUS_ROLE_DENIED, recovery=recovery, **role_denied_fields("exec", denial))


def _lock_error_result(exc: LockError, **fields: Any) -> dict[str, Any]:
    return _result(STATUS_LOCK_ERROR, **lock_error_fields(exc), **fields)


def run_exec(
    adb: Any,
    command: Sequence[str],
    *,
    owner: str | None,
    options: ExecOptions = ExecOptions(),
    lock_dir: str | Path | None = None,
    no_lock: bool = False,
) -> dict[str, Any]:
    """Run one lab-device command under the caller's lease and return a redacted structured result."""
    options.validate()

    def _run(lease: _Lease) -> dict[str, Any]:
        with _watchdogs(adb, lease, options) as (renewer, probe, warnings):
            return _supervise(adb, command, lease, options, renewer, probe, warnings)

    return run_on_lab_device(
        adb,
        "exec",
        _run,
        role_denied=lambda denial: _role_denied_result(denial, recover_reboot=options.recover_reboot),
        lock_error=_lock_error_result,
        owner=owner,
        lock_dir=lock_dir,
        no_lock=no_lock,
    )


def _wait(
    host: _HostProcess, deadline: float, options: ExecOptions, renewer: _LeaseRenewer, probe: _LivenessProbe
) -> str | None:
    """Wait for a host process. Return None when it ended by itself, else the status it must be killed for."""
    while host.proc.poll() is None:
        now = time.monotonic()
        if renewer.lost.is_set():
            return STATUS_LOCK_ERROR
        if probe.hung.is_set():
            return STATUS_DEVICE_HUNG
        if now >= deadline:
            return STATUS_TIMEOUT_KILLED
        if (
            options.stall_timeout_s > 0
            and now - host.last_output >= options.stall_timeout_s
            # Mid-failure, let the probe decide between a silent command and a hung device.
            and probe.consecutive_failures == 0
        ):
            return STATUS_STALL_TIMEOUT
        time.sleep(_POLL_S)
    return None


def _adbd_answers(adb: Any, options: ExecOptions, status: str) -> bool:
    """Tell after an abort whether device-side follow-ups are worth attempting.

    A short timeout or stall can fire before the watchdog collects N failures, so it gets as many attempts.
    """
    attempts = 1 if status in (STATUS_DEVICE_HUNG, STATUS_LOCK_ERROR) else options.probe_failures
    return any(_probe_once(adb, options) for _ in range(attempts))


def _watch(
    adb: Any, host: _HostProcess, marker: str, options: ExecOptions, renewer: _LeaseRenewer, probe: _LivenessProbe
) -> tuple[str, dict[str, Any]]:
    """See the command through to its end or to a limit, and clean up the device unless it ended by itself."""
    probing = options.probe_interval_s > 0
    if probing:
        probe.start()
    status = _wait(host, host.started + options.timeout_s + options.host_grace_s, options, renewer, probe)
    aborted_by_host = status is not None
    if aborted_by_host:
        host.kill(options.term_grace_s)
    else:
        host.drain()
    elapsed = host.elapsed()
    probe.stop()

    stdout, stdout_truncated = host.stdout.read()
    stderr, stderr_truncated = host.stderr.read()
    stdout, out_pids, out_mode = _split_handshake(stdout, marker)
    stderr, err_pids, err_mode = _split_handshake(stderr, marker)
    pids, mode = out_pids + err_pids, err_mode or out_mode
    probe_failures = probe.consecutive_failures

    remote_exit: int | None = None
    timed_out_by: str | None = None
    if status is None:
        remote_exit = host.proc.returncode
        device_timed_out = (
            mode in ("kill_after", "kill_only")
            and remote_exit in _DEVICE_TIMEOUT_CODES
            and elapsed >= options.timeout_s * 0.98
        )
        if device_timed_out:
            status, timed_out_by = STATUS_TIMEOUT_KILLED, "device"
        else:
            status = STATUS_OK if remote_exit == 0 else STATUS_NONZERO
        if remote_exit < 0:  # a signal hit the host adb client; the device reported nothing
            remote_exit = None
    elif status == STATUS_TIMEOUT_KILLED:
        timed_out_by = "host"

    adbd_answers = not (aborted_by_host and probing) or _adbd_answers(adb, options, status)
    if not adbd_answers and status in (STATUS_TIMEOUT_KILLED, STATUS_STALL_TIMEOUT):
        status, timed_out_by, probe_failures = STATUS_DEVICE_HUNG, None, options.probe_failures

    fields: dict[str, Any] = {
        "remote_exit_code": remote_exit,
        "elapsed_s": round(elapsed, 3),
        "stdout": stdout.decode("utf-8", "replace"),
        "stderr": stderr.decode("utf-8", "replace"),
        "stdout_truncated": stdout_truncated,
        "stderr_truncated": stderr_truncated,
        "timed_out_by": timed_out_by,
        "device_timeout": mode,
        "probe_failures": probe_failures,
    }
    killed_from_outside = status == STATUS_NONZERO and remote_exit is None
    if killed_from_outside or status not in (STATUS_OK, STATUS_NONZERO):
        fields["remote_cleanup"] = _cleanup_remote(adb, pids, options) if adbd_answers else "device_unresponsive"
    return status, fields


def _abort(adb: Any, host: _HostProcess, marker: str, options: ExecOptions) -> str:
    """Stop an interrupted command on both sides. Return the outcome on the device."""

    def _pids() -> list[int]:
        return _split_handshake(host.stderr.read()[0] + host.stdout.read()[0], marker)[1]

    # Without a pid nothing can be found on the device, and right after the start they may be on their way.
    while host.proc.poll() is None and host.elapsed() < options.probe_timeout_s and not _pids():
        time.sleep(_POLL_S)
    host.kill(options.term_grace_s)
    return _cleanup_remote(adb, _pids(), options)


def _supervise(
    adb: Any,
    command: Sequence[str],
    lease: _Lease,
    options: ExecOptions,
    renewer: _LeaseRenewer,
    probe: _LivenessProbe,
    warnings: list[str],
) -> dict[str, Any]:
    marker = f"phonelab-exec-{secrets.token_hex(8)}"
    host = _HostProcess([*adb._prefix(), "shell", build_remote_command(command, options, marker)])
    try:
        status, fields = _watch(adb, host, marker, options, renewer, probe)
    except BaseException as exc:
        exc.add_note(f"phonelab exec: interrupted, remote_cleanup={_abort(adb, host, marker, options)}")
        raise

    fields["warnings"] = warnings
    if options.recover_reboot:
        fields["recovery"] = {"requested": True, "outcome": "not_needed"}
    if status in (STATUS_OK, STATUS_NONZERO):
        fields["lease_renewals"] = renewer.renewals
        if status == STATUS_OK:
            return _result(status, exit_code=0, **fields)
        remote_exit = fields["remote_exit_code"]
        if remote_exit is None:
            fields["error"] = "the host adb process was killed from outside"
        else:
            fields["error"] = f"device command exited {remote_exit}"
        return _result(status, exit_code=remote_exit or 1, **fields)

    if status == STATUS_LOCK_ERROR:
        fields["lease_renewals"] = renewer.renewals
        return _lock_error_result(
            LockError("the lease was lost while the command ran; the command was stopped",
                      reason="lease_lost", retryable=False,
                      next_action="inspect `phonelab lock status` before touching the device"),
            **fields,
        )

    if options.capture_faults:
        if fields["remote_cleanup"] in ("device_unresponsive", "failed"):
            fields["faults"] = {"captured": False, "reason": "device shell is unresponsive"}
        else:
            fields["faults"] = _summarize_faults(adb, options)
    if status == STATUS_DEVICE_HUNG and options.recover_reboot:
        fields["recovery"] = _recover_by_reboot(adb, lease, options)

    fields["lease_renewals"] = renewer.renewals
    fields["error"], fields["next_action"] = {
        STATUS_TIMEOUT_KILLED: (
            f"device command exceeded {_duration(options.timeout_s)}s and was killed",
            "raise --timeout only if the command is known to need longer",
        ),
        STATUS_STALL_TIMEOUT: (
            f"device command was silent for {_duration(options.stall_timeout_s)}s and was killed",
            "the device still answers; check the command itself",
        ),
        STATUS_DEVICE_HUNG: (
            f"device stopped answering ({fields['probe_failures']} consecutive failed probes)",
            "stop using the device; re-run with --recover-reboot to reboot it, or ask the owner",
        ),
    }[status]
    if options.recover_reboot and fields["recovery"]["outcome"] == "recovered":
        fields["next_action"] = "the device was rebooted and is up again; re-stage any device state first"
    return _result(status, reason=status, retryable=False, **fields)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def refuse_before_resolve(args: argparse.Namespace) -> int | None:
    """Print a role refusal and return its exit code, or None to go on and resolve the device."""
    denial = _selector_denial(args)
    if denial is None:
        return None
    return _emit(args, redact_obj(_role_denied_result(denial, recover_reboot=args.recover_reboot)))


def handle_exec_cli(adb: Any, args: argparse.Namespace) -> int:
    result = run_exec(
        adb,
        command_from_args(args),
        owner=args.lock_owner,
        options=options_from_args(args),
        lock_dir=args.lock_dir,
        no_lock=args.no_lock,
    )
    return _emit(args, result)


def _emit(args: argparse.Namespace, result: dict[str, Any]) -> int:
    status, code = result["status"], int(result["exit_code"])
    if status not in (STATUS_OK, STATUS_LOCK_ERROR, STATUS_ROLE_DENIED):
        # A passed-through device exit code such as 4 must not be logged as lock contention.
        note_invocation_outcome("error")

    if args.json:
        # Strings are already redacted one by one; redacting serialized JSON could break its quoting.
        print(json.dumps(result, indent=2))
        return code
    sys.stdout.write(result["stdout"])
    sys.stdout.flush()
    sys.stderr.write(result["stderr"])
    for warning in result["warnings"]:
        print(f"warning: {warning}", file=sys.stderr)
    if status != STATUS_OK:
        print(f"phonelab exec: status={status} exit={code} elapsed={result['elapsed_s']}s: {result['error']}",
              file=sys.stderr)
        recovery = result["recovery"]
        if recovery:
            print(f"recovery: {recovery['outcome']}", file=sys.stderr)
        if result.get("next_action"):
            print(f"next: {result['next_action']}", file=sys.stderr)
    return code
