"""Authoritative typed CLI registry, order-independent global flags, diagnostics, and invocation metrics."""
from __future__ import annotations

import argparse
import contextvars
import difflib
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .adb import redact_text

REGISTRY_SCHEMA = "phonelab.cli-schema.v1"
RESULT_ENVELOPE_SCHEMA = "phonelab.result.v1"
INVOCATION_SCHEMA = "phonelab.invocation.v1"
OWNER_HANDOFF_EXIT_CODE = 20

DEFAULT_METRICS_PATH = Path.home() / ".local" / "state" / "phonelab" / "invocations.jsonl"
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

EXIT_CODES: dict[str, str] = {
    "0": "success",
    "1": "runtime or command failure",
    "2": "usage, argument, selector conflict, or device resolution error",
    "3": "refused, assertion failure, stale ref, fault detected, or wedge detected",
    "4": "lock contention, busy process, quarantine, or power/thermal gate",
    "30": "`exec`, `push`: --timeout expired and the command was killed (timeout_killed)",
    "31": "`exec`: device command was silent past --stall-timeout and was killed (stall_timeout)",
    "32": "`exec`, `push`: device stopped answering liveness probes (device_hung)",
    "20": (
        "reserved for structured owner handoffs "
        "(WAIT_UNLOCK, WAIT_AUTH, WAIT_USB_REPLUG, WAIT_RSA, WAIT_SETUP_WIZARD, WAIT_RESTORE)"
    ),
}

_DEVICE_GLOBAL_FLAGS = ("--serial", "--model", "--device", "--owner", "--json")
_SERIAL_GLOBAL_FLAGS = ("--serial", "--json")
_HOST_GLOBAL_FLAGS = ("--json",)

_GLOBAL_VALUE_FLAGS: dict[str, str] = {
    "--device": "device",
    "--serial": "serial",
    "--model": "model",
    "--owner": "lock_owner",
    "--lock-owner": "lock_owner",
}
_GLOBAL_CANONICAL_FLAG: dict[str, str] = {
    "device": "--device",
    "serial": "--serial",
    "model": "--model",
    "lock_owner": "--owner",
}
_SELECTOR_DESTS = ("serial", "device", "model")

_ALLOWED_OUTCOMES = frozenset(
    {"ok", "error", "usage_error", "refused", "contention", "handoff", "maps_denied"}
)
_ALLOWED_EVIDENCE_CLASSES = frozenset(
    {"control", "observation", "interaction", "verification", "host_only", "meta"}
)

_DISABLED_METRICS_VALUES = frozenset({"", "0", "false", "no", "none", "off"})

# Per-command flag typos where the correct flag exists on the same command.
_COMMON_FLAG_HINTS: dict[tuple[str, str], str] = {("faults snapshot", "--output"): "--out"}

# Explicit hints for common observed mistakes; NEVER silently substituted.
_COMMON_COMMAND_HINTS: dict[tuple[str, ...], tuple[str, str, str]] = {
    ("lock", "list"): ("unknown_subcommand", "lock status", "show lock state with `phonelab lock status`"),
    ("lock", "ls"): ("unknown_subcommand", "lock status", "show lock state with `phonelab lock status`"),
    ("lock", "show"): ("unknown_subcommand", "lock status", "show lock state with `phonelab lock status`"),
    ("lock", "info"): ("unknown_subcommand", "lock status", "show lock state with `phonelab lock status`"),
    ("lock", "take"): ("unknown_subcommand", "lock acquire", "acquire a lease with `phonelab lock acquire`"),
    ("lock", "unlock"): ("unknown_subcommand", "lock release", "release a lease with `phonelab lock release`"),
    ("lock", "free"): ("unknown_subcommand", "lock release", "release a lease with `phonelab lock release`"),
    ("lock", "rm"): ("unknown_subcommand", "lock release", "release a lease with `phonelab lock release`"),
    ("lock", "clear"): (
        "unknown_subcommand",
        "lock reconcile",
        "reconcile stale lock state with `phonelab lock reconcile --reason ...`",
    ),
    ("lock", "exec"): (
        "unknown_subcommand",
        "lock run",
        "run a lab-device command under an exclusive lease with `phonelab lock run -- <cmd>`",
    ),
    ("faults", "status"): (
        "unknown_subcommand",
        "faults check-gpu",
        "run `phonelab faults check-gpu` (or `phonelab faults snapshot` for a full snapshot)",
    ),
    ("faults", "gpu"): ("unknown_subcommand", "faults check-gpu", "run `phonelab faults check-gpu`"),
    ("faults", "check"): ("unknown_subcommand", "faults check-gpu", "run `phonelab faults check-gpu`"),
    ("faults", "health"): ("unknown_subcommand", "faults check-gpu", "run `phonelab faults check-gpu`"),
    ("vitals", "check-gpu"): (
        "misplaced_subcommand",
        "faults check-gpu",
        "`check-gpu` belongs under `faults`; run `phonelab faults check-gpu`",
    ),
    ("vitals", "gpu"): (
        "misplaced_subcommand",
        "faults check-gpu",
        "`check-gpu` belongs under `faults`; run `phonelab faults check-gpu`",
    ),
    ("vitals", "snapshot"): (
        "misplaced_subcommand",
        "faults snapshot",
        "`snapshot` belongs under `faults`; run `phonelab faults snapshot`",
    ),
    ("devices", "list"): (
        "unknown_subcommand",
        "devices",
        "`devices` takes no subcommand; run `phonelab devices`",
    ),
    ("devices", "ls"): (
        "unknown_subcommand",
        "devices",
        "`devices` takes no subcommand; run `phonelab devices`",
    ),
    ("telemetry", "status"): (
        "unknown_subcommand",
        "telemetry run",
        "run `phonelab telemetry run` (or `telemetry watch`)",
    ),
    ("status",): ("unknown_command", "lock status", "show lock state with `phonelab lock status`"),
    ("check-gpu",): (
        "unknown_command",
        "faults check-gpu",
        "`check-gpu` belongs under `faults`; run `phonelab faults check-gpu`",
    ),
    ("device",): ("unknown_command", "devices", "run `phonelab devices`"),
    ("screenshot",): ("unknown_command", "capture", "run `phonelab capture`"),
    ("screencap",): ("unknown_command", "capture", "run `phonelab capture`"),
    ("screenrecord",): ("unknown_command", "record", "run `phonelab record`"),
    ("maps",): ("unknown_command", "check-maps", "run `phonelab check-maps`"),
    ("dump",): ("unknown_command", "tree", "run `phonelab tree <logical_id>`"),
    ("ui",): ("unknown_command", "tree", "run `phonelab tree <logical_id>`"),
}

_EVIDENCE_CLASS_BY_COMMAND: dict[tuple[str, ...], str] = {
    ("devices",): "control",
    ("connect",): "control",
    ("lock", "status"): "control",
    ("lock", "acquire"): "control",
    ("lock", "renew"): "control",
    ("lock", "release"): "control",
    ("lock", "reconcile"): "control",
    ("lock", "run"): "control",
    ("provision-android",): "control",
    ("fastboot",): "control",
    ("patch-init-boot",): "control",
    ("inventory",): "observation",
    ("tree",): "observation",
    ("marks",): "observation",
    ("capture",): "observation",
    ("record",): "observation",
    ("vitals",): "observation",
    ("telemetry",): "observation",
    ("telemetry", "run"): "observation",
    ("telemetry", "watch"): "observation",
    ("faults", "snapshot"): "observation",
    ("faults", "check-gpu"): "observation",
    ("serve",): "observation",
    ("pull",): "observation",
    ("tap",): "interaction",
    ("double-tap",): "interaction",
    ("drag",): "interaction",
    ("swipe",): "interaction",
    ("key",): "interaction",
    ("launch",): "interaction",
    ("force-stop",): "interaction",
    ("dismiss-modals",): "interaction",
    ("cua", "demo"): "interaction",
    ("trail", "record"): "interaction",
    ("trail", "replay"): "interaction",
    ("bench",): "interaction",
    ("faults", "wrap"): "interaction",
    ("check-maps",): "verification",
    ("verify-apk",): "verification",
    ("stage-driver",): "verification",
    ("rm-staged",): "verification",
    ("ssim",): "host_only",
    ("trace",): "host_only",
    ("faults", "diff"): "host_only",
    ("telemetry", "stamp"): "host_only",
    ("telemetry", "view"): "host_only",
}

_DEFAULT_RUNS_DIR = "runs/phone-lab-runs"
_UNSET = object()


@dataclass(frozen=True)
class ArgSpec:
    """Typed schema descriptor for one positional argument or option."""

    dest: str
    flags: tuple[str, ...] = ()
    kind: str = "str"
    required: bool = False
    default: Any = _UNSET
    choices: tuple[str, ...] = ()
    nargs: int | str | None = None
    metavar: str | None = None
    action: str | None = None
    help: str = ""
    mutex_group: str | None = None

    @property
    def is_positional(self) -> bool:
        return len(self.flags) == 0

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.dest if self.is_positional else self.flags[0],
            "dest": self.dest,
            "positional": self.is_positional,
            "kind": self.kind,
            "required": self.required,
        }
        if self.flags:
            payload["flags"] = list(self.flags)
        if self.default is not _UNSET and self.default is not None:
            payload["default"] = list(self.default) if isinstance(self.default, tuple) else self.default
        if self.choices:
            payload["choices"] = list(self.choices)
        if self.nargs is not None:
            payload["nargs"] = self.nargs
        if self.metavar is not None:
            payload["metavar"] = self.metavar
        if self.help:
            payload["help"] = self.help
        return payload


@dataclass(frozen=True)
class CommandSpec:
    """Authoritative schema entry for a CLI command (typed or compatibility descriptor)."""

    path: tuple[str, ...]
    summary: str
    mode: str  # "typed" or "compat"
    args: tuple[ArgSpec, ...] = ()
    global_flags: tuple[str, ...] = _DEVICE_GLOBAL_FLAGS
    requires_device: bool = True
    mutating: bool = False
    uses_lock: bool = False
    passthrough_delimiter: bool = False
    evidence_class: str = "observation"
    exit_codes: tuple[str, ...] = ("0", "1", "2")
    version: str = "1.0"

    @property
    def name(self) -> str:
        return " ".join(self.path)

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.name,
            "path": list(self.path),
            "version": self.version,
            "mode": self.mode,
            "summary": self.summary,
            "requires_device": self.requires_device,
            "mutating": self.mutating,
            "uses_lock": self.uses_lock,
            "passthrough_delimiter": self.passthrough_delimiter,
            "evidence_class": self.evidence_class,
            "global_flags": list(self.global_flags),
            "exit_codes": {code: EXIT_CODES[code] for code in self.exit_codes if code in EXIT_CODES},
            "args": [arg.to_dict() for arg in self.args],
        }


@dataclass(frozen=True)
class GlobalFlags:
    """Order-independent global flags extracted before `--`."""

    serial: str | None = None
    model: str | None = None
    device: str | None = None
    lock_owner: str | None = None
    json: bool = False
    describe: bool = False

    def provided_selectors(self) -> list[str]:
        return [name for name in _SELECTOR_DESTS if getattr(self, name) is not None]

    def provided_flags(self) -> list[str]:
        out: list[str] = []
        for dest in ("serial", "model", "device", "lock_owner"):
            if getattr(self, dest) is not None:
                out.append(_GLOBAL_CANONICAL_FLAG[dest])
        if self.json:
            out.append("--json")
        return out


@dataclass(frozen=True)
class CliDiagnostic:
    """Concise, non-substituting CLI error diagnostic."""

    error: str
    reason: str
    retryable: bool = False
    suggestion: str | None = None
    next_action: str | None = None
    command: str | None = None
    exit_code: int = 2

    def to_envelope(self) -> dict[str, Any]:
        return build_result_envelope(
            ok=False,
            command=self.command,
            exit_code=self.exit_code,
            error=redact_text(self.error),
            reason=self.reason,
            retryable=self.retryable,
            suggestion=self.suggestion,
            next_action=self.next_action,
        )

    def format_text(self) -> str:
        lines = [
            f"error: {redact_text(self.error)}",
            f"reason: {self.reason} (retryable={'true' if self.retryable else 'false'})",
        ]
        if self.suggestion:
            lines.append(f"suggestion: {self.suggestion}")
        if self.next_action:
            lines.append(f"next: {self.next_action}")
        return "\n".join(lines)


class CliParseError(Exception):
    """Structured parse error raised by `RegistryArgumentParser` or global-flag validation."""

    def __init__(
        self,
        message: str,
        *,
        prog: str = "phonelab",
        diagnostic: CliDiagnostic | None = None,
    ) -> None:
        super().__init__(redact_text(message))
        self.prog = prog
        self.diagnostic = diagnostic


class RegistryArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that optionally raises `CliParseError` instead of exiting immediately."""

    def __init__(self, *args: Any, raise_on_error: bool = False, **kwargs: Any) -> None:
        self._raise_on_error = raise_on_error
        super().__init__(*args, **kwargs)

    def add_subparsers(self, **kwargs: Any) -> argparse._SubParsersAction:
        if self._raise_on_error and "parser_class" not in kwargs:
            kwargs["parser_class"] = _RaisingArgumentParser
        return super().add_subparsers(**kwargs)

    def error(self, message: str) -> None:  # type: ignore[override]
        if self._raise_on_error:
            raise CliParseError(message, prog=self.prog)
        super().error(message)


class _RaisingArgumentParser(RegistryArgumentParser):
    """Subparser class that propagates `raise_on_error=True` to all nested subcommands."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("raise_on_error", True)
        super().__init__(*args, **kwargs)


# ---------------------------------------------------------------------------
# Authoritative typed specs: `lock` (6 subcommands) + top-10 by call volume
# ---------------------------------------------------------------------------

TYPED_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec(
        path=("devices",),
        summary="list attached devices (ADB, fastboot, and configured SSH pool)",
        mode="typed",
        requires_device=False,
        mutating=False,
        uses_lock=False,
        evidence_class="control",
        exit_codes=("0", "2"),
        args=(
            ArgSpec(
                dest="pool",
                flags=("--pool",),
                kind="bool",
                action="store_true",
                default=False,
                help="include lock/quarantine state per device for pool scheduling",
            ),
            ArgSpec(
                dest="adb_only",
                flags=("--adb-only",),
                kind="bool",
                action="store_true",
                default=False,
                help="only query ADB (skip fastboot and configured SSH pool entries)",
            ),
            ArgSpec(
                dest="pool_config",
                flags=("--pool-config",),
                kind="str",
                help="override pool config path (default ~/.config/phonelab/pool.json)",
            ),
            ArgSpec(
                dest="host",
                flags=("--host",),
                kind="str",
                help="override host tag attached to listed pool entries",
            ),
        ),
    ),
    CommandSpec(
        path=("lock", "status"),
        summary="show lock and quarantine state",
        mode="typed",
        requires_device=False,
        mutating=False,
        uses_lock=False,
        evidence_class="control",
        exit_codes=("0", "2", "4"),
        args=(
            ArgSpec(
                dest="device_key",
                flags=("--device-key",),
                kind="str",
                help="explicit lock key (skip device resolution)",
            ),
            ArgSpec(
                dest="pool_config",
                flags=("--pool-config",),
                kind="str",
                help="override pool config path for fastboot/SSH alias lookup",
            ),
        ),
    ),
    CommandSpec(
        path=("lock", "acquire"),
        summary="acquire a cooperative device lock",
        mode="typed",
        requires_device=False,
        mutating=True,
        uses_lock=True,
        evidence_class="control",
        exit_codes=("0", "2", "4", "20"),
        args=(
            ArgSpec(
                dest="ttl",
                flags=("--ttl",),
                kind="float",
                default=1800.0,
                help="lock TTL in seconds (default 1800)",
            ),
            ArgSpec(
                dest="wait_timeout",
                flags=("--wait-timeout",),
                kind="float",
                default=0.0,
                help="bounded wait in seconds for another holder to release (default 0: fail immediately)",
            ),
            ArgSpec(
                dest="session",
                flags=("--session",),
                kind="bool",
                action="store_true",
                default=False,
                help="open a durable multi-turn session journal bound to this lease generation",
            ),
            ArgSpec(
                dest="workload",
                flags=("--workload",),
                kind="str",
                help="optional workload domain (e.g. gpu, edgetpu, freesched)",
            ),
            ArgSpec(
                dest="stage",
                flags=("--stage",),
                kind="str",
                help="optional active stage label visible to waiting callers",
            ),
            ArgSpec(
                dest="eta_s",
                flags=("--eta-s",),
                kind="float",
                help="optional expected remaining seconds until release (reported on contention)",
            ),
            ArgSpec(
                dest="pid",
                flags=("--pid",),
                kind="int",
                help="holder PID to monitor on this host (default: none; the lease lasts until release or TTL expiry)",
            ),
            ArgSpec(
                dest="process_start_token",
                flags=("--process-start-token",),
                kind="str",
                help="optional holder process start token",
            ),
            ArgSpec(
                dest="force",
                flags=("--force",),
                kind="bool",
                action="store_true",
                default=False,
                help="override an existing live lock",
            ),
            ArgSpec(
                dest="device_key",
                flags=("--device-key",),
                kind="str",
                help="explicit lock key (skip device resolution)",
            ),
            ArgSpec(
                dest="pool_config",
                flags=("--pool-config",),
                kind="str",
                help="override pool config path for fastboot/SSH alias lookup",
            ),
        ),
    ),
    CommandSpec(
        path=("lock", "renew"),
        summary="renew an existing cooperative device lock",
        mode="typed",
        requires_device=False,
        mutating=True,
        uses_lock=True,
        evidence_class="control",
        exit_codes=("0", "2", "4"),
        args=(
            ArgSpec(
                dest="ttl",
                flags=("--ttl",),
                kind="float",
                default=1800.0,
                help="new TTL in seconds (default 1800)",
            ),
            ArgSpec(
                dest="workload",
                flags=("--workload",),
                kind="str",
                help="optional updated workload label",
            ),
            ArgSpec(
                dest="stage",
                flags=("--stage",),
                kind="str",
                help="optional active stage label visible to waiting callers",
            ),
            ArgSpec(
                dest="eta_s",
                flags=("--eta-s",),
                kind="float",
                help="optional expected remaining seconds until release (reported on contention)",
            ),
            ArgSpec(
                dest="device_key",
                flags=("--device-key",),
                kind="str",
                help="explicit lock key (skip device resolution)",
            ),
            ArgSpec(
                dest="pool_config",
                flags=("--pool-config",),
                kind="str",
                help="override pool config path for fastboot/SSH alias lookup",
            ),
        ),
    ),
    CommandSpec(
        path=("lock", "release"),
        summary="release a cooperative device lock",
        mode="typed",
        requires_device=False,
        mutating=True,
        uses_lock=True,
        evidence_class="control",
        exit_codes=("0", "2", "4", "20"),
        args=(
            ArgSpec(
                dest="force",
                flags=("--force",),
                kind="bool",
                action="store_true",
                default=False,
                help="release even if owned by another owner",
            ),
            ArgSpec(
                dest="device_key",
                flags=("--device-key",),
                kind="str",
                help="explicit lock key (skip device resolution)",
            ),
            ArgSpec(
                dest="pool_config",
                flags=("--pool-config",),
                kind="str",
                help="override pool config path for fastboot/SSH alias lookup",
            ),
        ),
    ),
    CommandSpec(
        path=("lock", "reconcile"),
        summary="reconcile stale holder / dirty-device state and clear quarantine",
        mode="typed",
        requires_device=False,
        mutating=True,
        uses_lock=True,
        evidence_class="control",
        exit_codes=("0", "2", "4", "20"),
        args=(
            ArgSpec(
                dest="reason",
                flags=("--reason",),
                kind="str",
                required=True,
                help="reconciliation verification note",
            ),
            ArgSpec(
                dest="device_key",
                flags=("--device-key",),
                kind="str",
                help="explicit lock key (skip device resolution)",
            ),
            ArgSpec(
                dest="pool_config",
                flags=("--pool-config",),
                kind="str",
                help="override pool config path for fastboot/SSH alias lookup",
            ),
        ),
    ),
    CommandSpec(
        path=("lock", "run"),
        summary="run a command under an exclusive single-host lease (lab devices only)",
        mode="typed",
        requires_device=False,
        mutating=True,
        uses_lock=True,
        passthrough_delimiter=True,
        evidence_class="control",
        exit_codes=("0", "1", "2", "3", "4", "20"),
        args=(
            ArgSpec(
                dest="ttl",
                flags=("--ttl",),
                kind="float",
                default=60.0,
                help="lease TTL in seconds, renewed by heartbeat while running (default 60)",
            ),
            ArgSpec(
                dest="wait_timeout",
                flags=("--wait-timeout",),
                kind="float",
                default=30.0,
                help="bounded wait deadline in seconds when contending for lock (default 30)",
            ),
            ArgSpec(
                dest="heartbeat_interval",
                flags=("--heartbeat-interval",),
                kind="float",
                help="optional heartbeat renewal interval in seconds (default ttl/3, max 15)",
            ),
            ArgSpec(
                dest="workload",
                flags=("--workload",),
                kind="str",
                help="optional workload domain label",
            ),
            ArgSpec(
                dest="stage",
                flags=("--stage",),
                kind="str",
                help="optional active stage label visible to waiting callers",
            ),
            ArgSpec(
                dest="eta_s",
                flags=("--eta-s",),
                kind="float",
                help="optional expected remaining seconds until release (reported on contention)",
            ),
            ArgSpec(
                dest="grace_s",
                flags=("--grace-s",),
                kind="float",
                default=5.0,
                help="SIGTERM-to-SIGKILL grace period in seconds for child group quiescence (default 5)",
            ),
            ArgSpec(
                dest="device_key",
                flags=("--device-key",),
                kind="str",
                help="explicit lock key (skip device resolution)",
            ),
            ArgSpec(
                dest="pool_config",
                flags=("--pool-config",),
                kind="str",
                help="override pool config path for role check and host authority",
            ),
            ArgSpec(
                dest="run_cmd",
                kind="str",
                nargs=argparse.REMAINDER,
                required=False,
                help="child command to execute under exclusive lease (prefix with --)",
            ),
        ),
    ),
    CommandSpec(
        path=("exec",),
        summary="run a device shell command under a held lease with timeouts and a hang watchdog (lab devices only)",
        mode="typed",
        requires_device=True,
        mutating=True,
        uses_lock=True,
        passthrough_delimiter=True,
        evidence_class="interaction",
        exit_codes=("0", "1", "2", "3", "4", "30", "31", "32"),
        args=(
            ArgSpec(dest="timeout", flags=("--timeout",), kind="float", default=120.0, help="device-side limit in seconds before SIGTERM (default 120)"),
            ArgSpec(dest="kill_after", flags=("--kill-after",), kind="float", default=5.0, help="seconds from device-side SIGTERM to SIGKILL (default 5)"),
            ArgSpec(dest="host_grace", flags=("--host-grace",), kind="float", default=15.0, help="seconds past --timeout before the host adb process is killed (default 15)"),
            ArgSpec(dest="probe_interval", flags=("--probe-interval",), kind="float", default=15.0, help="seconds between side-channel liveness probes; 0 disables (default 15)"),
            ArgSpec(dest="probe_timeout", flags=("--probe-timeout",), kind="float", default=5.0, help="limit in seconds for each liveness probe (default 5)"),
            ArgSpec(dest="probe_failures", flags=("--probe-failures",), kind="int", default=2, help="consecutive failed probes that mean device_hung (default 2)"),
            ArgSpec(dest="stall_timeout", flags=("--stall-timeout",), kind="float", default=0.0, help="kill the command after this many seconds without output; 0 disables (default 0)"),
            ArgSpec(dest="renew_lease", flags=("--renew-lease",), kind="bool", action="store_true", default=False, help="keep the held lease renewed while the command runs"),
            ArgSpec(dest="capture_faults", flags=("--capture-faults",), kind="bool", action="store_true", default=True, help="add a bounded fault snapshot after a timeout, stall, or hang (default on)"),
            ArgSpec(dest="capture_faults", flags=("--no-capture-faults",), kind="bool", action="store_false", default=True, help="skip the fault snapshot"),
            ArgSpec(dest="recover_reboot", flags=("--recover-reboot",), kind="bool", action="store_true", default=False, help="on device_hung, reboot and wait for boot"),
            ArgSpec(
                dest="exec_cmd",
                kind="str",
                nargs=argparse.REMAINDER,
                required=False,
                help="device command after --; one argument is a shell script, several are quoted verbatim",
            ),
        ),
    ),
    CommandSpec(
        path=("push",),
        summary="copy one host file to the device under a held lease and verify its SHA-256 (lab devices only)",
        mode="typed",
        requires_device=True,
        mutating=True,
        uses_lock=True,
        evidence_class="interaction",
        exit_codes=("0", "1", "2", "3", "4", "30", "32"),
        args=(
            ArgSpec(dest="local_path", kind="str", required=True, help="host file to copy"),
            ArgSpec(dest="remote_path", kind="str", required=True, help="target below /data/local/tmp/ or /sdcard/Download/; a trailing / keeps the local file name"),
            ArgSpec(dest="timeout", flags=("--timeout",), kind="float", default=120.0, help="limit in seconds for the copy and its check before it is stopped (default 120)"),
            ArgSpec(dest="renew_lease", flags=("--renew-lease",), kind="bool", action="store_true", default=False, help="keep the held lease renewed during the copy"),
        ),
    ),
    CommandSpec(
        path=("inventory",),
        summary="print every display as JSON",
        mode="typed",
        requires_device=True,
        mutating=False,
        uses_lock=False,
        evidence_class="observation",
        exit_codes=("0", "1", "2"),
    ),
    CommandSpec(
        path=("tree",),
        summary="dump element tree with refs as JSON",
        mode="typed",
        requires_device=True,
        mutating=False,
        uses_lock=False,
        evidence_class="observation",
        exit_codes=("0", "1", "2"),
        args=(
            ArgSpec(
                dest="logical_id",
                kind="int",
                required=True,
                help="logical display id",
            ),
            ArgSpec(
                dest="treedump_jar",
                flags=("--treedump-jar",),
                kind="str",
                help="path to treedump.jar (or set PHONELAB_TREEDUMP_JAR)",
            ),
            ArgSpec(
                dest="app",
                flags=("--app",),
                kind="list",
                action="append",
                default=(),
                help="additional package name for text/act",
            ),
            ArgSpec(
                dest="fallback_uiautomator",
                flags=("--fallback-uiautomator",),
                kind="bool",
                action="store_true",
                default=False,
                mutex_group="fallback",
                help="use `uiautomator dump` XML directly instead of treedump.jar",
            ),
            ArgSpec(
                dest="no_fallback",
                flags=("--no-fallback",),
                kind="bool",
                action="store_true",
                default=False,
                mutex_group="fallback",
                help="fail instead of falling back to `uiautomator dump` if treedump.jar is missing or fails to attach",
            ),
        ),
    ),
    CommandSpec(
        path=("tap",),
        summary="tap a mark ('#N'), ref, or --xy/--pct coordinates with `input -d`",
        mode="typed",
        requires_device=True,
        mutating=True,
        uses_lock=True,
        evidence_class="interaction",
        exit_codes=("0", "1", "2", "3", "4"),
        args=(
            ArgSpec(
                dest="logical_id",
                kind="int",
                nargs="?",
                help="logical display id (optional with --xy/--pct)",
            ),
            ArgSpec(
                dest="target",
                kind="str",
                nargs="?",
                help="'#N' (mark number) or a ref",
            ),
            ArgSpec(
                dest="xy",
                flags=("--xy",),
                kind="str",
                help="pixel coordinates X,Y (bypasses accessibility tree)",
            ),
            ArgSpec(
                dest="pct",
                flags=("--pct",),
                kind="str",
                help="normalized coordinates FX,FY in [0.0, 1.0] (bypasses accessibility tree)",
            ),
            ArgSpec(
                dest="display",
                flags=("--display",),
                kind="str",
                help="display selector for --xy/--pct ('active', 'cover', 'inner', 'agent', or logical id)",
            ),
            ArgSpec(
                dest="expect_ref",
                flags=("--expect-ref",),
                kind="str",
                help="refuse unless the target resolves to this ref (stale-overlay guard)",
            ),
            ArgSpec(
                dest="include_system",
                flags=("--include-system",),
                kind="bool",
                action="store_true",
                default=False,
                help="number system windows too (must match the `marks` call)",
            ),
            ArgSpec(
                dest="treedump_jar",
                flags=("--treedump-jar",),
                kind="str",
                help="path to treedump.jar (or set PHONELAB_TREEDUMP_JAR)",
            ),
            ArgSpec(
                dest="app",
                flags=("--app",),
                kind="list",
                action="append",
                default=(),
                help="additional package that may be tapped (default: the two Cua apps only)",
            ),
            ArgSpec(
                dest="fallback_uiautomator",
                flags=("--fallback-uiautomator",),
                kind="bool",
                action="store_true",
                default=False,
                mutex_group="fallback",
                help="use `uiautomator dump` XML directly instead of treedump.jar",
            ),
            ArgSpec(
                dest="no_fallback",
                flags=("--no-fallback",),
                kind="bool",
                action="store_true",
                default=False,
                mutex_group="fallback",
                help="fail instead of falling back to `uiautomator dump` if treedump.jar is missing or fails to attach",
            ),
        ),
    ),
    CommandSpec(
        path=("capture",),
        summary="capture one or a burst of still PNGs from a display",
        mode="typed",
        requires_device=True,
        mutating=False,
        uses_lock=False,
        evidence_class="observation",
        exit_codes=("0", "1", "2", "3"),
        args=(
            ArgSpec(dest="display", flags=("--display",), kind="str", help="display selector: active, inner, cover, agent, logical id, or sf_id"),
            ArgSpec(dest="out", flags=("--out",), kind="str", help="output PNG path (or directory for burst)"),
            ArgSpec(dest="assert_nonblack", flags=("--assert-nonblack",), kind="bool", action="store_true", default=False, help="fail if captured frame looks black/blank"),
            ArgSpec(dest="min_bytes", flags=("--min-bytes",), kind="int", default=10_000, help="minimum PNG byte size for --assert-nonblack"),
            ArgSpec(dest="crop_status_bar", flags=("--crop-status-bar",), kind="bool", action="store_true", default=False, help="crop display status_bar_px from top of PNG"),
            ArgSpec(dest="burst", flags=("--burst",), kind="int", default=1, help="number of frames to capture"),
            ArgSpec(dest="interval_ms", flags=("--interval-ms",), kind="int", default=500, help="delay between burst frames in ms"),
            ArgSpec(
                dest="focus_guard",
                flags=("--focus-guard",),
                kind="bool",
                action="store_true",
                default=False,
                help="fail closed (exit 20) on active call, expanded notification shade, or non-allowed foreground",
            ),
            ArgSpec(
                dest="allowed_package",
                flags=("--allowed-package",),
                kind="list",
                action="append",
                default=(),
                help="allowed foreground package for focus guard (repeatable; implies --focus-guard)",
            ),
            ArgSpec(dest="runs_dir", flags=("--runs-dir",), kind="str", default=_DEFAULT_RUNS_DIR),
            ArgSpec(dest="device_tag", flags=("--device-tag",), kind="str", help="override the device tag (derived from model by default)"),
        ),
    ),
    CommandSpec(
        path=("record",),
        summary="record a verified screenrecord MP4 clip from a display",
        mode="typed",
        requires_device=True,
        mutating=False,
        uses_lock=False,
        evidence_class="observation",
        exit_codes=("0", "1", "2", "3"),
        args=(
            ArgSpec(dest="duration", flags=("--duration",), kind="int", default=15, help="recording duration in seconds (default 15)"),
            ArgSpec(dest="display", flags=("--display",), kind="str", help="display selector: active, inner, cover, agent, logical id, or sf_id"),
            ArgSpec(dest="out", flags=("--out",), kind="str", help="output MP4 path"),
            ArgSpec(dest="bit_rate", flags=("--bit-rate",), kind="int", help="screenrecord --bit-rate in bps"),
            ArgSpec(dest="size", flags=("--size",), kind="str", help="screenrecord --size WIDTHxHEIGHT"),
            ArgSpec(dest="no_keyframe", flags=("--no-keyframe",), kind="bool", action="store_true", default=False, help="skip writing keyframe PNG"),
            ArgSpec(dest="no_assert_nonblack", flags=("--no-assert-nonblack",), kind="bool", action="store_true", default=False, help="do not fail when keyframe looks black/blank"),
            ArgSpec(
                dest="focus_guard",
                flags=("--focus-guard",),
                kind="bool",
                action="store_true",
                default=False,
                help="fail closed (exit 20) on active call, expanded notification shade, or non-allowed foreground",
            ),
            ArgSpec(
                dest="allowed_package",
                flags=("--allowed-package",),
                kind="list",
                action="append",
                default=(),
                help="allowed foreground package for focus guard (repeatable; implies --focus-guard)",
            ),
            ArgSpec(dest="runs_dir", flags=("--runs-dir",), kind="str", default=_DEFAULT_RUNS_DIR),
            ArgSpec(dest="device_tag", flags=("--device-tag",), kind="str", help="override the device tag (derived from model by default)"),
        ),
    ),
    CommandSpec(
        path=("swipe",),
        summary="swipe from (x1,y1) to (x2,y2) via `input -d`",
        mode="typed",
        requires_device=True,
        mutating=True,
        uses_lock=True,
        evidence_class="interaction",
        exit_codes=("0", "1", "2", "4"),
        args=(
            ArgSpec(dest="coords", kind="int", nargs="*", help="optional x1 y1 x2 y2 pixel coordinates"),
            ArgSpec(dest="display", flags=("--display",), kind="str", help="display selector: 'active', 'cover', 'inner', 'agent', or logical id"),
            ArgSpec(dest="from_xy", flags=("--from",), kind="str", help="start pixel coordinates X1,Y1"),
            ArgSpec(dest="to_xy", flags=("--to",), kind="str", help="end pixel coordinates X2,Y2"),
            ArgSpec(dest="from_pct", flags=("--from-pct",), kind="str", help="start normalized coordinates FX1,FY1 in [0, 1]"),
            ArgSpec(dest="to_pct", flags=("--to-pct",), kind="str", help="end normalized coordinates FX2,FY2 in [0, 1]"),
            ArgSpec(dest="duration", flags=("--duration",), kind="int", default=300, help="gesture duration in ms (default 300)"),
        ),
    ),
    CommandSpec(
        path=("key",),
        summary="send keyevent via `input -d`",
        mode="typed",
        requires_device=True,
        mutating=True,
        uses_lock=True,
        evidence_class="interaction",
        exit_codes=("0", "1", "2", "4"),
        args=(
            ArgSpec(dest="keycode", kind="str", required=True, help="Android keycode (e.g. KEYCODE_BACK, KEYCODE_HOME, 4)"),
            ArgSpec(dest="display", flags=("--display",), kind="str", help="display selector: 'active', 'cover', 'inner', 'agent', or logical id"),
            ArgSpec(dest="hold_ms", flags=("--hold-ms",), kind="int", help="hold for 1–60000 ms (requires input keyevent --duration)"),
        ),
    ),
    CommandSpec(
        path=("pull",),
        summary="copy a device file to the host and report SHA-256",
        mode="typed",
        requires_device=True,
        mutating=False,
        uses_lock=True,
        evidence_class="observation",
        exit_codes=("0", "1", "2", "4"),
        args=(
            ArgSpec(dest="remote_path", kind="str", required=True),
            ArgSpec(dest="local_path", kind="str", required=True),
        ),
    ),
    CommandSpec(
        path=("check-maps",),
        summary="verify loaded driver library in /proc/<pid>/maps",
        mode="typed",
        requires_device=True,
        mutating=False,
        uses_lock=False,
        evidence_class="verification",
        exit_codes=("0", "1", "2", "3"),
        args=(
            ArgSpec(dest="package", kind="str", required=True, help="target package name"),
            ArgSpec(dest="lib_pattern", kind="str", required=True, help="regex or substring matching expected driver .so"),
            ArgSpec(dest="pid", flags=("--pid",), kind="int", help="explicit process pid (default: resolved via pidof)"),
            ArgSpec(
                dest="evidence",
                flags=("--evidence",),
                kind="bool",
                action="store_true",
                default=False,
                help="non-root evidence mode (never runs su; separates claim, verdict, and evidence_tier)",
            ),
            ArgSpec(
                dest="claim",
                flags=("--claim",),
                kind="choice",
                choices=("library_loaded", "active_renderer"),
                default="library_loaded",
                help="claim to verify in --evidence mode (default: library_loaded)",
            ),
            ArgSpec(
                dest="best_effort",
                flags=("--best-effort",),
                kind="bool",
                action="store_true",
                default=False,
                help="in --evidence mode, exit 0 on unavailable while keeping verified=false (fallback still fails)",
            ),
        ),
    ),
)

TYPED_SPECS_BY_PATH: dict[tuple[str, ...], CommandSpec] = {spec.path: spec for spec in TYPED_SPECS}

_TYPE_CONVERTERS = {
    "str": str,
    "int": int,
    "float": float,
}


def register_typed_command(
    subparsers: argparse._SubParsersAction,
    spec: CommandSpec,
    *,
    parents: Sequence[argparse.ArgumentParser] = (),
) -> argparse.ArgumentParser:
    """Register an argparse subparser directly from a typed `CommandSpec`."""
    parser = subparsers.add_parser(spec.path[-1], help=spec.summary, parents=list(parents))
    mutex_groups: dict[str, argparse._MutuallyExclusiveGroup] = {}
    for arg in spec.args:
        target: argparse.ArgumentParser | argparse._MutuallyExclusiveGroup = parser
        if arg.mutex_group:
            if arg.mutex_group not in mutex_groups:
                mutex_groups[arg.mutex_group] = parser.add_mutually_exclusive_group()
            target = mutex_groups[arg.mutex_group]
        kwargs: dict[str, Any] = {}
        if arg.help:
            kwargs["help"] = arg.help
        if arg.metavar is not None:
            kwargs["metavar"] = arg.metavar
        if arg.choices:
            kwargs["choices"] = arg.choices
        if arg.nargs is not None:
            kwargs["nargs"] = arg.nargs
        if arg.action:
            kwargs["action"] = arg.action
            if arg.default is not _UNSET:
                kwargs["default"] = list(arg.default) if isinstance(arg.default, tuple) else arg.default
            elif arg.action == "append":
                kwargs["default"] = []
        else:
            if arg.kind in _TYPE_CONVERTERS and arg.kind != "str":
                kwargs["type"] = _TYPE_CONVERTERS[arg.kind]
            if arg.default is not _UNSET:
                kwargs["default"] = list(arg.default) if isinstance(arg.default, tuple) else arg.default
        if arg.is_positional:
            target.add_argument(arg.dest, **kwargs)
        else:
            if arg.required:
                kwargs["required"] = True
            target.add_argument(*arg.flags, dest=arg.dest, **kwargs)
    return parser


def _action_kind(action: argparse.Action) -> str:
    if isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction)):
        return "bool"
    if isinstance(action, argparse._AppendAction):
        return "list"
    if action.choices is not None:
        return "choice"
    if action.type is int:
        return "int"
    if action.type is float:
        return "float"
    if action.type is Path:
        return "path"
    return "str"


def _introspect_args(parser: argparse.ArgumentParser, *, exclude_flags: set[str]) -> tuple[ArgSpec, ...]:
    specs: list[ArgSpec] = []
    seen_dests: set[str] = set()
    for action in parser._actions:
        if isinstance(action, (argparse._HelpAction, argparse._SubParsersAction)):
            continue
        opts = tuple(action.option_strings)
        if opts and any(opt in exclude_flags for opt in opts):
            continue
        if action.dest in seen_dests and not opts:
            continue
        seen_dests.add(action.dest)
        default: Any = _UNSET if action.default is None else action.default
        if isinstance(default, list):
            default = tuple(default)
        choices = tuple(str(c) for c in action.choices) if action.choices is not None else ()
        nargs = None if action.nargs in (None, 0) else action.nargs
        specs.append(
            ArgSpec(
                dest=action.dest,
                flags=opts,
                kind=_action_kind(action),
                required=bool(action.required) if opts else (nargs not in ("?", "*", argparse.REMAINDER)),
                default=default,
                choices=choices,
                nargs=nargs,
                metavar=action.metavar if isinstance(action.metavar, str) else None,
                help=action.help or "",
            )
        )
    return tuple(specs)


def _infer_global_flags(parser: argparse.ArgumentParser) -> tuple[str, ...]:
    opts = set(parser._option_string_actions.keys())
    if "--device" in opts and "--serial" in opts:
        return _DEVICE_GLOBAL_FLAGS
    if "--serial" in opts:
        return _SERIAL_GLOBAL_FLAGS
    return _HOST_GLOBAL_FLAGS


def _compat_spec_for_parser(
    path: tuple[str, ...],
    parser: argparse.ArgumentParser,
    summary: str,
) -> CommandSpec:
    global_flags = _infer_global_flags(parser)
    exclude = {"--help", "-h", *global_flags, "--lock-owner", "--allow-emulators", "--wireless", "--lock-dir", "--no-lock"}
    args = _introspect_args(parser, exclude_flags=exclude)
    has_remainder = any(a.nargs == argparse.REMAINDER for a in args) or path == ("fastboot",)
    evidence = _EVIDENCE_CLASS_BY_COMMAND.get(path, "observation")
    requires_device = global_flags != _HOST_GLOBAL_FLAGS and path not in (
        ("lock", "status"),
        ("lock", "acquire"),
        ("lock", "renew"),
        ("lock", "release"),
        ("lock", "reconcile"),
        ("lock", "run"),
    )
    mutating = path in {
        ("connect",),
        ("double-tap",),
        ("drag",),
        ("force-stop",),
        ("launch",),
        ("dismiss-modals",),
        ("stage-driver",),
        ("rm-staged",),
        ("cua", "demo"),
        ("trail", "record"),
        ("trail", "replay"),
        ("bench",),
        ("faults", "wrap"),
        ("provision-android",),
        ("fastboot",),
    }
    uses_lock = path in {
        ("double-tap",),
        ("drag",),
        ("force-stop",),
        ("launch",),
        ("dismiss-modals",),
        ("stage-driver",),
        ("rm-staged",),
        ("marks",),
        ("cua", "demo"),
        ("trail", "record"),
        ("trail", "replay"),
        ("bench",),
    }
    exit_codes: tuple[str, ...] = ("0", "1", "2")
    if uses_lock or path in {("vitals",), ("bench",)}:
        exit_codes = ("0", "1", "2", "3", "4")
    elif path in {("faults", "diff"), ("faults", "check-gpu"), ("faults", "wrap"), ("verify-apk",)}:
        exit_codes = ("0", "1", "2", "3")
    return CommandSpec(
        path=path,
        summary=summary,
        mode="compat",
        args=args,
        global_flags=global_flags,
        requires_device=requires_device,
        mutating=mutating,
        uses_lock=uses_lock,
        passthrough_delimiter=has_remainder,
        evidence_class=evidence,
        exit_codes=exit_codes,
    )


def _walk_subparsers(
    parser: argparse.ArgumentParser,
    prefix: tuple[str, ...] = (),
) -> list[tuple[tuple[str, ...], argparse.ArgumentParser, str]]:
    found: list[tuple[tuple[str, ...], argparse.ArgumentParser, str]] = []
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        help_by_name = {ca.dest: (ca.help or "") for ca in action._choices_actions}
        for name, subparser in action.choices.items():
            path = prefix + (name,)
            summary = help_by_name.get(name, "")
            child_subs = [a for a in subparser._actions if isinstance(a, argparse._SubParsersAction)]
            if child_subs:
                if not any(a.required for a in child_subs):
                    found.append((path, subparser, summary))
                found.extend(_walk_subparsers(subparser, path))
            else:
                found.append((path, subparser, summary))
    return found


def build_registry(parser: argparse.ArgumentParser) -> dict[tuple[str, ...], CommandSpec]:
    """Build the complete command registry covering 100% of registered CLI commands."""
    registry: dict[tuple[str, ...], CommandSpec] = {}
    for path, subparser, summary in _walk_subparsers(parser):
        if path in TYPED_SPECS_BY_PATH:
            registry[path] = TYPED_SPECS_BY_PATH[path]
        else:
            registry[path] = _compat_spec_for_parser(path, subparser, summary)
    return registry


def verify_typed_spec_parity(parser: argparse.ArgumentParser) -> list[str]:
    """Verify every typed `CommandSpec` matches its live `argparse` subparser 1:1."""
    errors: list[str] = []
    live = {path: sp for path, sp, _ in _walk_subparsers(parser)}
    for path, spec in TYPED_SPECS_BY_PATH.items():
        if path not in live:
            errors.append(f"typed spec {spec.name!r} missing from parser")
            continue
        sp = live[path]
        global_opts = {"--help", "-h", *spec.global_flags, "--lock-owner", "--allow-emulators", "--wireless", "--lock-dir", "--no-lock"}
        live_args = _introspect_args(sp, exclude_flags=global_opts)
        live_by_key = {(a.dest, a.flags): a for a in live_args}
        spec_by_key = {(a.dest, a.flags): a for a in spec.args}
        if set(live_by_key) != set(spec_by_key):
            missing = sorted(set(live_by_key) - set(spec_by_key))
            extra = sorted(set(spec_by_key) - set(live_by_key))
            errors.append(f"{spec.name!r} arg mismatch missing={missing} extra={extra}")
            continue
        for key, sa in spec_by_key.items():
            la = live_by_key[key]
            if la.kind != sa.kind:
                errors.append(f"{spec.name!r} arg {sa.dest!r} kind spec={sa.kind} live={la.kind}")
            if la.nargs != sa.nargs:
                errors.append(f"{spec.name!r} arg {sa.dest!r} nargs spec={sa.nargs} live={la.nargs}")
            if la.required != sa.required:
                errors.append(f"{spec.name!r} arg {sa.dest!r} required spec={sa.required} live={la.required}")
    return errors


def build_result_envelope(
    *,
    ok: bool,
    exit_code: int,
    command: str | None = None,
    error: str | None = None,
    reason: str | None = None,
    retryable: bool | None = None,
    suggestion: str | None = None,
    next_action: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Build a versioned `phonelab.result.v1` JSON result envelope."""
    payload: dict[str, Any] = {
        "schema": RESULT_ENVELOPE_SCHEMA,
        "ok": ok,
        "exit_code": exit_code,
    }
    if command is not None:
        payload["command"] = command
    if error is not None:
        payload["error"] = error
    if reason is not None:
        payload["reason"] = reason
    if retryable is not None:
        payload["retryable"] = retryable
    if suggestion is not None:
        payload["suggestion"] = suggestion
    if next_action is not None:
        payload["next_action"] = next_action
    payload.update(extra)
    return payload


def build_describe_payload(parser: argparse.ArgumentParser) -> dict[str, Any]:
    """Emit the complete `--describe` JSON schema covering 100% of commands."""
    registry = build_registry(parser)
    commands = [registry[path].to_dict() for path in sorted(registry)]
    typed_count = sum(1 for spec in registry.values() if spec.mode == "typed")
    compat_count = len(commands) - typed_count
    return {
        "schema": REGISTRY_SCHEMA,
        "result_schema": RESULT_ENVELOPE_SCHEMA,
        "invocation_schema": INVOCATION_SCHEMA,
        "program": parser.prog,
        "command_count": len(commands),
        "typed_count": typed_count,
        "compat_count": compat_count,
        "global_flags": [
            {
                "flags": ["--device"],
                "dest": "device",
                "kind": "str",
                "description": "select device by codename, product, model, or tag (order-independent before --)",
            },
            {
                "flags": ["--serial"],
                "dest": "serial",
                "kind": "str",
                "description": "select device by exact transport serial (never logged; order-independent before --)",
            },
            {
                "flags": ["--model"],
                "dest": "model",
                "kind": "str",
                "description": "select device by model name (order-independent before --)",
            },
            {
                "flags": ["--owner", "--lock-owner"],
                "dest": "lock_owner",
                "kind": "str",
                "description": "cooperative device lock owner identity (order-independent before --)",
            },
            {
                "flags": ["--json"],
                "dest": "json",
                "kind": "bool",
                "description": "emit structured JSON output (order-independent before --)",
            },
        ],
        "reserved_exit_codes": {"owner_handoff": OWNER_HANDOFF_EXIT_CODE},
        "exit_codes": dict(EXIT_CODES),
        "commands": commands,
    }


def _collect_option_arity(parser: argparse.ArgumentParser) -> dict[str, int]:
    """Map every non-global option flag to how many following tokens it consumes."""
    arity: dict[str, int] = {}

    def _visit(p: argparse.ArgumentParser) -> None:
        for action in p._actions:
            if isinstance(action, argparse._SubParsersAction):
                for sp in action.choices.values():
                    _visit(sp)
                continue
            if not action.option_strings:
                continue
            if isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction, argparse._HelpAction, argparse._CountAction)):
                n = 0
            elif isinstance(action.nargs, int):
                n = action.nargs
            elif action.nargs is None:
                n = 1
            else:
                n = 0
            for opt in action.option_strings:
                if opt in _GLOBAL_VALUE_FLAGS or opt in ("--json", "--describe"):
                    continue
                arity[opt] = max(arity.get(opt, 0), n)

    _visit(parser)
    return arity


def _collect_flag_locations(parser: argparse.ArgumentParser) -> dict[str, list[str]]:
    """Map option flags to the commands that accept them for misplaced-flag diagnostics."""
    locations: dict[str, set[str]] = {}
    for path, sp, _ in _walk_subparsers(parser):
        cmd_name = " ".join(path)
        for opt in sp._option_string_actions:
            if opt in ("-h", "--help"):
                continue
            locations.setdefault(opt, set()).add(cmd_name)
    return {opt: sorted(cmds) for opt, cmds in locations.items()}


def _split_delimiter(argv: Sequence[str]) -> tuple[list[str], list[str] | None]:
    tokens = list(argv)
    try:
        idx = tokens.index("--")
    except ValueError:
        return tokens, None
    return tokens[:idx], tokens[idx + 1 :]


def extract_global_flags(
    argv: Sequence[str],
    option_arity: Mapping[str, int] | None = None,
) -> tuple[GlobalFlags, list[str], list[str] | None]:
    """Hoist order-independent global flags anywhere before `--`; preserve tail verbatim."""
    head, tail = _split_delimiter(argv)
    arity = option_arity or {}

    values: dict[str, str] = {}
    want_json = False
    want_describe = False
    remaining: list[str] = []

    i = 0
    while i < len(head):
        tok = head[i]

        if tok == "--json":
            want_json = True
            i += 1
            continue
        if tok == "--describe":
            want_describe = True
            i += 1
            continue

        matched_flag: str | None = None
        inline_val: str | None = None
        if tok in _GLOBAL_VALUE_FLAGS:
            matched_flag = tok
        elif tok.startswith("--") and "=" in tok:
            prefix, val = tok.split("=", 1)
            if prefix in _GLOBAL_VALUE_FLAGS:
                matched_flag = prefix
                inline_val = val

        if matched_flag is not None:
            dest = _GLOBAL_VALUE_FLAGS[matched_flag]
            if inline_val is not None:
                value = inline_val
                i += 1
            else:
                if i + 1 >= len(head):
                    diag = CliDiagnostic(
                        error=f"option {matched_flag} requires a value",
                        reason="missing_flag_value",
                        retryable=False,
                        next_action=f"pass a value after {matched_flag}",
                    )
                    raise CliParseError(diag.error, diagnostic=diag)
                value = head[i + 1]
                i += 2

            if dest in values and values[dest] != value:
                canonical = _GLOBAL_CANONICAL_FLAG[dest]
                diag = CliDiagnostic(
                    error=f"conflicting values supplied for {canonical}",
                    reason="conflicting_selectors" if dest in _SELECTOR_DESTS else "conflicting_flags",
                    retryable=False,
                    next_action=f"pass {canonical} once with a single value",
                )
                raise CliParseError(diag.error, diagnostic=diag)
            values[dest] = value
            continue

        # Preserve unknown or command-specific options and skip their argument value(s)
        # so values like `--reason "--device"` are never mistaken for global flags.
        remaining.append(tok)
        consume = 0
        if tok in arity:
            consume = arity[tok]
        elif tok.startswith("--") and "=" not in tok:
            consume = 0
        i += 1
        for _ in range(consume):
            if i < len(head):
                remaining.append(head[i])
                i += 1

    flags = GlobalFlags(
        serial=values.get("serial"),
        model=values.get("model"),
        device=values.get("device"),
        lock_owner=values.get("lock_owner"),
        json=want_json,
        describe=want_describe,
    )

    selectors = flags.provided_selectors()
    if len(selectors) > 1:
        names = ", ".join(_GLOBAL_CANONICAL_FLAG[s] for s in selectors)
        diag = CliDiagnostic(
            error=f"conflicting device selectors: {names} cannot be combined",
            reason="conflicting_selectors",
            retryable=False,
            suggestion=None,
            next_action="re-run with a single device selector (--device, --model, or --serial)",
        )
        raise CliParseError(diag.error, diagnostic=diag)

    return flags, remaining, tail


def _command_path_from_args(args: argparse.Namespace) -> tuple[str, ...]:
    cmd = getattr(args, "command", None)
    if not cmd:
        return ()
    sub_attr = f"{cmd}_command"
    sub = getattr(args, sub_attr, None)
    if sub:
        return (str(cmd), str(sub))
    return (str(cmd),)


def _command_path_from_tokens(
    tokens: Sequence[str],
    registry: Mapping[tuple[str, ...], CommandSpec],
) -> tuple[str, ...]:
    positionals = [t for t in tokens if not t.startswith("-")]
    if len(positionals) >= 2 and (positionals[0], positionals[1]) in registry:
        return (positionals[0], positionals[1])
    if positionals and (positionals[0],) in registry:
        return (positionals[0],)
    return ()


def _guess_command_label(tokens: Sequence[str], registry: Mapping[tuple[str, ...], CommandSpec]) -> str | None:
    """Return a safe command label for diagnostics (known path or redacted token)."""
    known = _command_path_from_tokens(tokens, registry)
    if known:
        return " ".join(known)
    positionals = [t for t in tokens if not t.startswith("-")]
    if not positionals:
        return None
    if len(positionals) >= 2 and positionals[0] in {p[0] for p in registry if len(p) == 2}:
        return f"{positionals[0]} {positionals[1]}"
    return positionals[0]


def _extract_command_positionals(tokens: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    for tok in tokens:
        if tok.startswith("-"):
            break
        out.append(tok)
        if len(out) >= 2:
            break
    return tuple(out)


def _format_suggestion_next(suggestion: str, extra: str | None = None) -> str:
    if extra:
        return f"{extra} (commands are never auto-substituted)"
    return f"run `phonelab {suggestion}` (commands are never auto-substituted)"


def diagnose_parse_error(
    message: str,
    *,
    tokens: Sequence[str],
    parser: argparse.ArgumentParser,
    registry: Mapping[tuple[str, ...], CommandSpec],
) -> CliDiagnostic:
    """Produce a concise structured diagnostic without ever substituting a command."""
    pos = _extract_command_positionals(tokens)
    known_cmd = _command_path_from_tokens(tokens, registry)
    cmd_label = " ".join(known_cmd) if known_cmd else _guess_command_label(tokens, registry)
    top_commands = sorted({p[0] for p in registry})
    flag_locations = _collect_flag_locations(parser)

    # 1. Explicit curated hints (lock list, faults status, vitals check-gpu, etc.)
    hint_key = pos if pos in _COMMON_COMMAND_HINTS else pos[:1]
    if hint_key in _COMMON_COMMAND_HINTS:
        reason, suggestion, next_text = _COMMON_COMMAND_HINTS[hint_key]
        error_msg = (
            f"unknown subcommand {pos[1]!r} for {pos[0]!r}"
            if len(hint_key) == 2
            else f"unknown command {pos[0]!r}"
        )
        return CliDiagnostic(
            error=error_msg,
            reason=reason,
            retryable=False,
            suggestion=suggestion,
            next_action=_format_suggestion_next(suggestion, next_text),
            command=cmd_label,
        )

    # 2. Unrecognized arguments / misplaced flags
    if "unrecognized arguments:" in message:
        tail = message.split("unrecognized arguments:", 1)[1].strip()
        bad_tokens = tail.split()
        bad_flags = [t.split("=", 1)[0] for t in bad_tokens if t.startswith("-")]
        if bad_flags:
            flag = bad_flags[0]
            hinted = _COMMON_FLAG_HINTS.get((cmd_label or "", flag))
            if hinted:
                return CliDiagnostic(
                    error=f"unknown flag {flag!r}",
                    reason="unknown_flag",
                    retryable=False,
                    suggestion=hinted,
                    next_action=f"use {hinted} with `phonelab {cmd_label}`",
                    command=cmd_label,
                )
            owners = [c for c in flag_locations.get(flag, []) if c != cmd_label]
            if owners:
                shown = ", ".join(f"`{c}`" for c in owners[:3])
                return CliDiagnostic(
                    error=f"flag {flag!r} is not supported by `{cmd_label or 'phonelab'}`",
                    reason="misplaced_flag",
                    retryable=False,
                    suggestion=owners[0],
                    next_action=f"{flag} is accepted by {shown}; re-run with the right command",
                    command=cmd_label,
                )
            matches = difflib.get_close_matches(flag, sorted(flag_locations), n=1, cutoff=0.6)
            if matches:
                return CliDiagnostic(
                    error=f"unknown flag {flag!r}",
                    reason="unknown_flag",
                    retryable=False,
                    suggestion=matches[0],
                    next_action=f"did you mean {matches[0]}? run `phonelab --describe` for valid flags",
                    command=cmd_label,
                )
            return CliDiagnostic(
                error=f"unknown flag {flag!r}",
                reason="unknown_flag",
                retryable=False,
                next_action="run `phonelab --describe` to inspect valid flags",
                command=cmd_label,
            )

        # Extra positional after a known command (e.g. `devices list`) or misplaced subcommand
        extra_pos = bad_tokens[0] if bad_tokens else ""
        if pos and (pos[0], extra_pos) in _COMMON_COMMAND_HINTS:
            reason, suggestion, next_text = _COMMON_COMMAND_HINTS[(pos[0], extra_pos)]
            return CliDiagnostic(
                error=f"unexpected argument {extra_pos!r} for {pos[0]!r}",
                reason=reason,
                retryable=False,
                suggestion=suggestion,
                next_action=_format_suggestion_next(suggestion, next_text),
                command=cmd_label,
            )
        if known_cmd and len(known_cmd) == 1:
            children = sorted(p[1] for p in registry if len(p) == 2 and p[0] == known_cmd[0])
            if children:
                close = difflib.get_close_matches(extra_pos, children, n=1, cutoff=0.5)
                if close:
                    sug = f"{known_cmd[0]} {close[0]}"
                    return CliDiagnostic(
                        error=f"unknown subcommand {extra_pos!r} for {known_cmd[0]!r}",
                        reason="unknown_subcommand",
                        retryable=False,
                        suggestion=sug,
                        next_action=_format_suggestion_next(sug),
                        command=f"{known_cmd[0]} {extra_pos}",
                    )
        return CliDiagnostic(
            error=redact_text(message),
            reason="unexpected_argument",
            retryable=False,
            next_action="run `phonelab --describe` to inspect command arguments",
            command=cmd_label,
        )

    # 3. Invalid choice (unknown top-level command or subcommand)
    if "invalid choice:" in message:
        if len(pos) >= 2:
            parent_cmd, bad_sub = pos[0], pos[1]
            sibling_subs = sorted(p[1] for p in registry if len(p) == 2 and p[0] == parent_cmd)
            if sibling_subs:
                close = difflib.get_close_matches(bad_sub, sibling_subs, n=1, cutoff=0.5)
                if close:
                    sug = f"{parent_cmd} {close[0]}"
                    return CliDiagnostic(
                        error=f"unknown subcommand {bad_sub!r} for {parent_cmd!r}",
                        reason="unknown_subcommand",
                        retryable=False,
                        suggestion=sug,
                        next_action=_format_suggestion_next(sug),
                        command=f"{parent_cmd} {bad_sub}",
                    )
            # Check if bad_sub belongs under a different parent command
            other_parents = sorted(p[0] for p in registry if len(p) == 2 and p[1] == bad_sub and p[0] != parent_cmd)
            if other_parents:
                sug = f"{other_parents[0]} {bad_sub}"
                return CliDiagnostic(
                    error=f"subcommand {bad_sub!r} does not belong under {parent_cmd!r}",
                    reason="misplaced_subcommand",
                    retryable=False,
                    suggestion=sug,
                    next_action=_format_suggestion_next(sug, f"`{bad_sub}` belongs under `{other_parents[0]}`"),
                    command=f"{parent_cmd} {bad_sub}",
                )
            return CliDiagnostic(
                error=f"unknown subcommand {bad_sub!r} for {parent_cmd!r}",
                reason="unknown_subcommand",
                retryable=False,
                next_action=f"valid `{parent_cmd}` subcommands: {', '.join(sibling_subs)}" if sibling_subs else "run `phonelab --describe`",
                command=f"{parent_cmd} {bad_sub}",
            )

        if pos:
            bad_cmd = pos[0]
            close = difflib.get_close_matches(bad_cmd, top_commands, n=1, cutoff=0.6)
            sug = close[0] if close else None
            return CliDiagnostic(
                error=f"unknown command {bad_cmd!r}",
                reason="unknown_command",
                retryable=False,
                suggestion=sug,
                next_action=_format_suggestion_next(sug) if sug else "run `phonelab --describe` to list supported commands",
                command=bad_cmd,
            )

    # 4. Missing required command / subcommand / flag / invalid value
    if "the following arguments are required:" in message:
        missing = message.split("the following arguments are required:", 1)[1].strip()
        return CliDiagnostic(
            error=redact_text(message),
            reason="missing_required_argument",
            retryable=False,
            next_action=f"provide required argument(s): {missing}",
            command=cmd_label,
        )

    if "expected one argument" in message:
        return CliDiagnostic(
            error=redact_text(message),
            reason="missing_flag_value",
            retryable=False,
            next_action="supply a value for the flag or check `phonelab --describe`",
            command=cmd_label,
        )

    if "not allowed with argument" in message:
        return CliDiagnostic(
            error=redact_text(message),
            reason="conflicting_flags",
            retryable=False,
            next_action="remove one of the mutually exclusive flags and re-run",
            command=cmd_label,
        )

    return CliDiagnostic(
        error=redact_text(message),
        reason="usage_error",
        retryable=False,
        next_action="run `phonelab --describe` to inspect valid command syntax",
        command=cmd_label,
    )


def has_json_flag_before_delimiter(argv: Sequence[str]) -> bool:
    """Return True if `--json` appears anywhere before the first `--` delimiter."""
    head, _ = _split_delimiter(argv)
    return "--json" in head


def parse_cli(
    parser: argparse.ArgumentParser,
    argv: Sequence[str],
) -> tuple[argparse.Namespace | None, GlobalFlags, tuple[str, ...]]:
    """Parse CLI argv with order-independent global flags and strict `--` preservation."""
    option_arity = _collect_option_arity(parser)
    registry = build_registry(parser)
    flags, remaining, tail = extract_global_flags(argv, option_arity=option_arity)

    if flags.describe:
        return None, flags, ("describe",)

    # Reattach child arguments after `--` verbatim so REMAINDER commands receive them intact.
    parse_tokens = list(remaining)
    if tail is not None:
        parse_tokens.extend(["--", *tail])

    try:
        args = parser.parse_args(parse_tokens)
    except CliParseError as exc:
        diag = exc.diagnostic or diagnose_parse_error(
            str(exc),
            tokens=remaining,
            parser=parser,
            registry=registry,
        )
        raise CliParseError(diag.error, prog=exc.prog, diagnostic=diag) from None

    path = _command_path_from_args(args)
    spec = registry.get(path)

    if spec is not None:
        allowed_globals = set(spec.global_flags)
        for dest in ("serial", "model", "device", "lock_owner"):
            val = getattr(flags, dest)
            if val is not None:
                canonical = _GLOBAL_CANONICAL_FLAG[dest]
                if canonical not in allowed_globals:
                    diag = CliDiagnostic(
                        error=f"flag {canonical!r} is not supported by `{spec.name}`",
                        reason="unsupported_global_flag",
                        retryable=False,
                        next_action=f"remove {canonical}; `{spec.name}` does not accept that global selector",
                        command=spec.name,
                    )
                    raise CliParseError(diag.error, diagnostic=diag)
                setattr(args, dest, val)
        if flags.json:
            setattr(args, "json", True)
        elif not hasattr(args, "json"):
            setattr(args, "json", False)

    return args, flags, path


# ---------------------------------------------------------------------------
# D17: Sanitized local invocation telemetry
# ---------------------------------------------------------------------------


@dataclass
class _InvocationContext:
    lease_wait_ms: int = 0
    outcome: str | None = None
    evidence_class: str | None = None


_INVOCATION_CTX: contextvars.ContextVar[_InvocationContext | None] = contextvars.ContextVar(
    "phonelab_invocation_ctx",
    default=None,
)


def begin_invocation_context() -> contextvars.Token[_InvocationContext | None]:
    """Start a scoped invocation metrics context for the current `main()` call."""
    return _INVOCATION_CTX.set(_InvocationContext())


def end_invocation_context(
    token: contextvars.Token[_InvocationContext | None],
) -> tuple[int, str | None, str | None]:
    """Restore previous invocation metrics context and return `(lease_wait_ms, outcome, evidence_class)`."""
    ctx = _INVOCATION_CTX.get()
    _INVOCATION_CTX.reset(token)
    if ctx is None:
        return 0, None, None
    return max(0, int(ctx.lease_wait_ms)), ctx.outcome, ctx.evidence_class


def note_lease_wait_ms(wait_ms: int) -> None:
    """Accumulate real lease wait latency (ms) on the active invocation context, if any."""
    ctx = _INVOCATION_CTX.get()
    if ctx is None:
        return
    ms = max(0, int(wait_ms))
    if ms > 0:
        ctx.lease_wait_ms += ms


def note_invocation_outcome(outcome: str) -> None:
    """Override the active invocation's telemetry outcome with an allowlisted label."""
    ctx = _INVOCATION_CTX.get()
    if ctx is None:
        return
    if outcome in _ALLOWED_OUTCOMES:
        ctx.outcome = outcome


def note_invocation_evidence_class(evidence_class: str) -> None:
    """Override the active invocation's telemetry evidence_class with an allowlisted label."""
    ctx = _INVOCATION_CTX.get()
    if ctx is None:
        return
    if evidence_class in _ALLOWED_EVIDENCE_CLASSES:
        ctx.evidence_class = evidence_class


def _outcome_for_exit(exit_code: int) -> str:
    if exit_code == 0:
        return "ok"
    if exit_code == 2:
        return "usage_error"
    if exit_code == 3:
        return "refused"
    if exit_code == 4:
        return "contention"
    if exit_code == OWNER_HANDOFF_EXIT_CODE:
        return "handoff"
    return "error"


def _running_under_tests() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    argv0 = sys.argv[0] if sys.argv else ""
    if "unittest" in argv0 or "pytest" in argv0:
        return True
    return False


def resolve_metrics_path() -> Path | None:
    """Resolve local invocation JSONL path; disabled in tests unless `PHONELAB_METRICS_PATH` is set."""
    if "PHONELAB_METRICS_PATH" in os.environ:
        raw = os.environ["PHONELAB_METRICS_PATH"].strip()
        if raw.lower() in _DISABLED_METRICS_VALUES:
            return None
        return Path(raw).expanduser()
    if os.environ.get("PHONELAB_DISABLE_METRICS", "").strip().lower() in ("1", "true", "yes"):
        return None
    if _running_under_tests():
        return None
    return DEFAULT_METRICS_PATH


def record_invocation(
    *,
    operation: str,
    exit_code: int,
    duration_ms: int,
    lease_wait_ms: int = 0,
    evidence_class: str = "meta",
    outcome: str | None = None,
    metrics_path: Path | None = None,
) -> dict[str, Any]:
    """Append one sanitized JSONL invocation record (never raw args, credentials, paths, or serials)."""
    safe_operation = operation if operation else "unknown"
    safe_outcome = outcome if outcome in _ALLOWED_OUTCOMES else _outcome_for_exit(exit_code)
    safe_evidence = evidence_class if evidence_class in _ALLOWED_EVIDENCE_CLASSES else "meta"
    record: dict[str, Any] = {
        "schema": INVOCATION_SCHEMA,
        "ts": datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "operation": safe_operation,
        "outcome": safe_outcome,
        "exit_code": int(exit_code),
        "duration_ms": max(0, int(duration_ms)),
        "lease_wait_ms": max(0, int(lease_wait_ms)),
        "evidence_class": safe_evidence,
    }
    target = metrics_path if metrics_path is not None else resolve_metrics_path()
    if target is None:
        return record
    try:
        if target.is_symlink() or target.parent.is_symlink():
            return record
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if target.parent.is_symlink() or target.is_symlink():
            return record
        line = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(target, os.O_CREAT | os.O_APPEND | os.O_WRONLY | _NOFOLLOW, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass
    return record
