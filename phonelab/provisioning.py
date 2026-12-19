"""Explicit-serial lab commands. No discovery, environment fallback or shell passthrough."""
from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import Path

from .adb import AdbError
from .devices import assert_lab_device
from .init_boot import patch_init_boot


def register_provisioning_cli(sub) -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="emit a JSON receipt")
    common.add_argument("--dry-run", action="store_true", help="plan only; no devices or output files")
    lab = argparse.ArgumentParser(add_help=False, parents=[common])
    lab.add_argument("--serial", help="exact transport serial of a configured lab device")
    lab.add_argument("--pool-config", help="override local pool.json path")
    sub.add_parser("provision-android", parents=[lab], allow_abbrev=False,
                   help="complete setup on an authenticated Android lab device")
    fb = sub.add_parser("fastboot", parents=[lab], allow_abbrev=False,
                        help="run a guarded fastboot operation on a lab device")
    fb.add_argument("--allow-lab-userdata-wipe", action="store_true")
    fb.add_argument("--allow-role-override", action="store_true")
    fb.add_argument("-w", action="store_true")
    fb.add_argument("--set-active", metavar="SLOT")
    fb.add_argument("operation", nargs="*", help="one operation, optionally after --")
    image = sub.add_parser("patch-init-boot", parents=[common], allow_abbrev=False,
                           help="inspect or add a lab key overlay to an unsigned v4 image")
    image.add_argument("--input", type=Path, required=True)
    image.add_argument("--output", type=Path)
    image.add_argument("--adb-pubkey", type=Path, action="append", default=[])
    image.add_argument("--inspect", action="store_true", help="read header only; no keys or output needed")


def _fastboot_operation(args: argparse.Namespace, preferred_slot: str) -> list[str]:
    # Parse one complete operation rather than forwarding arbitrary options. In
    # particular, a second selector or a bundled short option must never reach USB.
    words = args.operation
    if args.w:
        words = ["-w", *words]
    if args.set_active is not None:
        words = [f"--set-active={args.set_active}", *words]
    wipe = False
    slot = None
    match words:
        case ["-w"]:
            wipe = True
        case [option] if option.startswith("--set-active="):
            slot = option.split("=", 1)[1]
        case ["set_active" | "--set-active", value]:
            slot = value
            words = ["set_active", value]
        case ["getvar", name] if re.fullmatch(r"[\w:.-]+", name) and not name.startswith("-"):
            pass
        case ["reboot" | "reboot-bootloader" | "continue"] | ["reboot", "bootloader" | "fastboot" | "recovery"]:
            pass
        case ["erase" | "format", partition] | ["flash", partition, _]:
            if not re.fullmatch(r"[a-zA-Z0-9_][\w.-]*", partition) or words[-1].startswith("-"):
                raise AdbError("invalid fastboot partition or image")
            wipe = partition.lower().removesuffix("_a").removesuffix("_b") in ("userdata", "metadata")
        case _:
            raise AdbError("expected one supported fastboot operation; extra options are not allowed")
    if wipe and not args.allow_lab_userdata_wipe:
        raise AdbError("destructive operation requires --allow-lab-userdata-wipe")
    if slot is not None:
        if slot not in ("a", "b"):
            raise AdbError("slot must be a or b")
        if preferred_slot and slot != preferred_slot and not args.allow_role_override:
            raise AdbError("slot conflicts with preferred_slot; requires --allow-role-override")
    return words


_SETUP = (
    "settings put global device_provisioned 1",
    "settings put secure user_setup_complete 1",
    "settings put global adb_allowed_connection_time 0",
    "settings put global stay_on_while_plugged_in 3",
    "pm disable-user --user 0 com.google.android.setupwizard",
    "input keyevent KEYCODE_HOME",
)


def _run(tool: str, serial: str, words: list[str]) -> str:
    # Keep argv and untrusted device output out of exceptions and receipts.
    try:
        result = subprocess.run([tool, "-s", serial, *words], capture_output=True,
                                text=True, timeout=300 if tool == "fastboot" else 20)
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        raise AdbError(f"{tool} unavailable, timed out or returned invalid output") from None
    if result.returncode:
        raise AdbError(f"{tool} failed (exit {result.returncode})")
    if tool == "fastboot":
        return result.stdout + "\n" + result.stderr
    return result.stdout.strip()


def _provision(serial: str, dry_run: bool) -> dict:
    receipt = {"steps": list(_SETUP)}
    if dry_run:
        return receipt
    if _run("adb", serial, ["get-state"]) != "device":
        raise AdbError("authenticated ADB state 'device' required")
    if _run("adb", serial, ["shell", "getprop", "ro.adb.secure"]) != "1":
        raise AdbError("provisioning requires ro.adb.secure=1")
    for command in _SETUP:
        try:
            _run("adb", serial, ["shell", *command.split()])
        except AdbError:
            if not command.startswith("pm "):
                raise
            receipt["warning"] = "could not disable setup wizard"
    return receipt


def handle_provisioning_cli(args: argparse.Namespace) -> dict:
    if args.command == "patch-init-boot":
        return patch_init_boot(args.input, args.output, args.adb_pubkey,
                               inspect=args.inspect, dry_run=args.dry_run)
    entry = assert_lab_device(args.serial, args.pool_config)
    if args.command == "fastboot":
        if args.serial != (entry.fastboot_serial or entry.serial):
            raise AdbError("--serial must match the configured fastboot transport")
        operation = _fastboot_operation(args, entry.preferred_slot)
        receipt = {"operation": operation[0]}
        if operation[0] == "set_active":
            receipt["slot"] = operation[1]
        if not args.dry_run:
            response = _run("fastboot", args.serial, operation)
            if operation == ["getvar", "current-slot"]:
                slot = re.search(r"^current-slot:\s*([ab])\s*$", response, re.M)
                if slot:
                    receipt["slot"] = slot[1]
        return receipt
    if args.serial != (entry.adb_serial or entry.serial):
        raise AdbError("--serial must match the configured ADB transport")
    return _provision(args.serial, args.dry_run)
