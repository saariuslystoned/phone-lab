"""`phonelab push`: copy one host file to a lab device under the caller's lease, and verify it there.

It passes the same gates as `phonelab exec` and runs under the same host watchdog: one deadline for everything,
and liveness probes that report a wedged device long before it.

adbd deletes an existing target before it starts to copy. So the copy gets a temporary name next to the target
and replaces it only after its SHA-256 matched: an aborted push leaves the old file or the complete new one.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import secrets
import shlex
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Any

from .adb import AdbError
from .exec_cmd import (
    STATUS_DEVICE_HUNG,
    STATUS_EXIT_CODES,
    STATUS_LOCK_ERROR,
    STATUS_OK,
    STATUS_ROLE_DENIED,
    STATUS_TIMEOUT_KILLED,
    ExecOptions,
    _adbd_answers,
    _bounded_run,
    _duration,
    _HostProcess,
    _Lease,
    _LeaseRenewer,
    _LivenessProbe,
    _selector_denial,
    _wait,
    _watchdogs,
    lock_error_fields,
    role_denied_fields,
    run_on_lab_device,
)
from .lock import LockError
from .registry import build_result_envelope
from .vitals import redact_obj

STATUS_FAILED = "failed"
STATUS_PATH_DENIED = "path_denied"

_EXIT_CODES: dict[str, int] = {STATUS_OK: 0, STATUS_FAILED: 1, STATUS_PATH_DENIED: 3, **STATUS_EXIT_CODES}

# The shell user's scratch directory, and the folder that `stage-driver` and `rm-staged` use. With a root adbd
# any other path could replace a system file.
REMOTE_ROOTS = ("/data/local/tmp", "/sdcard/Download")


def options_from_args(args: argparse.Namespace) -> ExecOptions:
    return ExecOptions(timeout_s=args.timeout, host_grace_s=0.0, renew_lease=args.renew_lease)


def usage_error(args: argparse.Namespace) -> str | None:
    """Return a usage message, or None. Runs before any device is contacted."""
    local = Path(args.local_path)
    if not local.is_file():
        return f"push copies one regular file; not found: {local}"
    if not os.access(local, os.R_OK):
        return f"local file is not readable: {local}"
    try:
        options_from_args(args).validate()
    except ValueError as exc:
        return str(exc)
    return None


# ---------------------------------------------------------------------------
# Remote path
# ---------------------------------------------------------------------------


def target_path(local_path: str | Path, remote_path: str) -> str:
    """A trailing slash keeps the local file name."""
    return remote_path + Path(local_path).name if remote_path.endswith("/") else remote_path


def path_denial(remote: str) -> str | None:
    """Return why this device path is refused, or None for a plain path below an allowed directory."""
    allowed = any(remote.startswith(f"{root}/") for root in REMOTE_ROOTS)
    if allowed and posixpath.normpath(remote) == remote and remote.isprintable():
        return None
    return f"{remote!r} is not a plain file path below {' or '.join(REMOTE_ROOTS)}"


def _check_script(remote: str) -> str:
    """Report what the path alone cannot show: a symlink that leads elsewhere, or a directory at the target."""
    path = PurePosixPath(remote)
    root = next(root for root in REMOTE_ROOTS if path.is_relative_to(root))
    steps = " ".join(shlex.quote(str(step)) for step in (path, *path.parents) if step.is_relative_to(root))
    return (
        f'for p in {steps}; do [ -L "$p" ] && echo symlink; done; '
        f"[ -d {shlex.quote(remote)} ] && echo directory; echo checked"
    )


def _publish_script(temp: str, remote: str, digest: str) -> str:
    temp, remote = shlex.quote(temp), shlex.quote(remote)
    return f"case $(sha256sum {temp}) in {digest}*) mv -f {temp} {remote} && echo published;; *) echo mismatch;; esac"


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


class _Stopped(Exception):
    """The push ended early, with this status and these result fields."""

    def __init__(self, status: str, **fields: Any) -> None:
        super().__init__(status)
        self.status = status
        self.fields = fields


def _result(status: str, local: Path, remote: str, **fields: Any) -> dict[str, Any]:
    """Every status returns the same keys, so callers can read them without guards."""
    payload: dict[str, Any] = {
        "status": status,
        "local_path": str(local),
        "remote_path": remote,
        "bytes": None,
        "sha256": None,
        "elapsed_s": 0.0,
        "lease_renewals": 0,
        "remote_cleanup": None,
        "warnings": [],
        "redacted": True,
    }
    payload.update(fields)
    return build_result_envelope(ok=status == STATUS_OK, exit_code=_EXIT_CODES[status], command="push", **payload)


def _path_denied_fields(denial: str) -> dict[str, Any]:
    return {
        "error": f"push refused: {denial}",
        "reason": "path_forbidden",
        "retryable": False,
        "next_action": f"name a file below {' or '.join(REMOTE_ROOTS)}; end a directory with / to keep the local name",
    }


def run_push(
    adb: Any,
    local_path: str | Path,
    remote_path: str,
    *,
    owner: str | None,
    options: ExecOptions = ExecOptions(host_grace_s=0.0),
    lock_dir: str | Path | None = None,
    no_lock: bool = False,
) -> dict[str, Any]:
    """Copy one host file to a lab device under the caller's lease and return a redacted structured result."""
    options.validate()
    local, remote = Path(local_path), target_path(local_path, remote_path)
    return run_on_lab_device(
        adb,
        "push",
        lambda lease: _run_leased(adb, local, remote, lease, options),
        role_denied=lambda denial: _result(STATUS_ROLE_DENIED, local, remote, **role_denied_fields("push", denial)),
        lock_error=lambda exc: _result(STATUS_LOCK_ERROR, local, remote, **lock_error_fields(exc)),
        owner=owner,
        lock_dir=lock_dir,
        no_lock=no_lock,
    )


def _run_leased(adb: Any, local: Path, remote: str, lease: _Lease, options: ExecOptions) -> dict[str, Any]:
    if denial := path_denial(remote):
        return _result(STATUS_PATH_DENIED, local, remote, **_path_denied_fields(denial))
    try:
        with local.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            size = stream.tell()
    except OSError as exc:
        return _result(STATUS_FAILED, local, remote, error=f"cannot read the local file: {exc.strerror}",
                       reason="local_file_error", retryable=False)

    temp = f"{posixpath.dirname(remote)}/.phonelab-push-{secrets.token_hex(8)}"
    with _watchdogs(adb, lease, options) as (renewer, probe, warnings):
        try:
            status, fields = _copy(adb, local, remote, temp, digest, options, renewer, probe)
        except BaseException as exc:
            exc.add_note(f"phonelab push: interrupted, remote_cleanup={_remove(adb, temp, options)}")
            raise
        if status == STATUS_OK:
            fields.update(bytes=size, sha256=digest)
        return _result(status, local, remote, warnings=warnings, lease_renewals=renewer.renewals, **fields)


def _copy(
    adb: Any,
    local: Path,
    remote: str,
    temp: str,
    digest: str,
    options: ExecOptions,
    renewer: _LeaseRenewer,
    probe: _LivenessProbe,
) -> tuple[str, dict[str, Any]]:
    """Check the target, copy, verify, publish. A failed copy is removed again as far as the device lets us."""
    started = time.monotonic()
    copying = False

    def _call(*argv: str) -> str:
        return _adb_call(adb, argv, started + options.timeout_s, options, renewer, probe)

    if options.probe_interval_s > 0:
        probe.start()
    try:
        found = _call("shell", _check_script(remote)).split()
        if "symlink" in found:
            raise _Stopped(STATUS_PATH_DENIED, **_path_denied_fields(f"{remote!r} leads through a symlink"))
        if "directory" in found:
            raise _Stopped(STATUS_PATH_DENIED, **_path_denied_fields(f"{remote!r} is a directory"))
        if "checked" not in found:
            raise _Stopped(STATUS_FAILED, error="the device did not complete the check of the target path",
                           reason="check_failed", retryable=False)
        copying = True
        _call("push", str(local.absolute()), temp)
        if "published" not in _call("shell", _publish_script(temp, remote, digest)):
            raise _Stopped(STATUS_FAILED, error="the SHA-256 on the device does not match the local file",
                           reason="sha256_mismatch", retryable=True)
        return STATUS_OK, {"elapsed_s": round(time.monotonic() - started, 3)}
    except _Stopped as stopped:
        status, fields = stopped.status, {**stopped.fields, "elapsed_s": round(time.monotonic() - started, 3)}

    answers = True
    if status in (STATUS_TIMEOUT_KILLED, STATUS_DEVICE_HUNG, STATUS_LOCK_ERROR):
        answers = _adbd_answers(adb, options, status)
        if not answers and status == STATUS_TIMEOUT_KILLED:
            status = STATUS_DEVICE_HUNG
        fields.update(_watchdog_fields(status, options))
    elif status == STATUS_FAILED:
        # Name the files as the caller did, not by the temporary name and the absolute host path.
        fields["error"] = fields["error"].replace(temp, remote).replace(str(local.absolute()), str(local))
    if copying:
        fields["remote_cleanup"] = _remove(adb, temp, options) if answers else "device_unresponsive"
    return status, fields


def _watchdog_fields(status: str, options: ExecOptions) -> dict[str, Any]:
    """Explain why the watchdog stopped the push."""
    if status == STATUS_LOCK_ERROR:
        return lock_error_fields(
            LockError("the lease was lost during the push; the push was stopped", reason="lease_lost", retryable=False,
                      next_action="inspect `phonelab lock status` before touching the device")
        )
    error, next_action = {
        STATUS_TIMEOUT_KILLED: (
            f"the push exceeded {_duration(options.timeout_s)}s and was stopped",
            "raise --timeout for a large file or a slow connection",
        ),
        STATUS_DEVICE_HUNG: (
            "device stopped answering",
            "stop using the device; `phonelab exec --recover-reboot` can reboot it, or ask the owner",
        ),
    }[status]
    return {"error": error, "reason": status, "retryable": False, "next_action": next_action}


def _adb_call(
    adb: Any,
    argv: tuple[str, ...],
    deadline: float,
    options: ExecOptions,
    renewer: _LeaseRenewer,
    probe: _LivenessProbe,
) -> str:
    """Run one adb command under the watchdog and return its output. Any other ending raises `_Stopped`."""
    host = _HostProcess([*adb._prefix(), *argv])
    try:
        status = _wait(host, deadline, options, renewer, probe)
    except BaseException:
        host.kill(options.term_grace_s)
        raise
    if status is not None:
        host.kill(options.term_grace_s)
        raise _Stopped(status)
    host.drain()
    if code := host.proc.returncode:
        detail = " ".join(host.stderr.read()[0].decode("utf-8", "replace").split()).removeprefix("adb: error: ")
        raise _Stopped(STATUS_FAILED, error=f"the copy failed: {detail[:400] or f'adb ended with {code}'}",
                       reason="copy_failed", retryable=False)
    return host.stdout.read()[0].decode("utf-8", "replace")


def _remove(adb: Any, temp: str, options: ExecOptions) -> str:
    """Delete the partial copy. adbd usually does that itself when the connection closes."""
    name = shlex.quote(temp)
    script = f"rm -f {name}; [ -e {name} ] || echo gone"
    try:
        code, out = _bounded_run([*adb._prefix(), "shell", script], options.cleanup_timeout_s)
    except AdbError:
        return "failed"
    return "cleaned" if code == 0 and "gone" in out else "failed"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def refuse_before_resolve(args: argparse.Namespace) -> int | None:
    """Print a refusal that needs no device and return its exit code, or None to go on and resolve the device."""
    local, remote = Path(args.local_path), target_path(args.local_path, args.remote_path)
    if denial := _selector_denial(args):
        result = _result(STATUS_ROLE_DENIED, local, remote, **role_denied_fields("push", denial))
    elif denial := path_denial(remote):
        result = _result(STATUS_PATH_DENIED, local, remote, **_path_denied_fields(denial))
    else:
        return None
    return _emit(args, redact_obj(result))


def handle_push_cli(adb: Any, args: argparse.Namespace) -> int:
    result = run_push(
        adb,
        args.local_path,
        args.remote_path,
        owner=args.lock_owner,
        options=options_from_args(args),
        lock_dir=args.lock_dir,
        no_lock=args.no_lock,
    )
    return _emit(args, result)


def _emit(args: argparse.Namespace, result: dict[str, Any]) -> int:
    status, code = result["status"], int(result["exit_code"])
    if args.json:
        print(json.dumps(result, indent=2))
        return code
    for warning in result["warnings"]:
        print(f"warning: {warning}", file=sys.stderr)
    if status == STATUS_OK:
        print(f"{result['remote_path']}: pushed {result['bytes']} bytes, sha256 {result['sha256']}")
        return code
    print(f"phonelab push: status={status} exit={code} elapsed={result['elapsed_s']}s: {result['error']}",
          file=sys.stderr)
    if result.get("next_action"):
        print(f"next: {result['next_action']}", file=sys.stderr)
    return code
