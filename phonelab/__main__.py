"""CLI: `python3 -m phonelab devices | connect | lock | exec | inventory | vitals | bench | faults | telemetry | capture | record | ssim | tree | marks | tap | double-tap | drag | swipe | key | launch | force-stop | dismiss-modals | stage-driver | push | pull | rm-staged | check-maps | verify-apk | serve | cua demo | trace | trail`."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import sys
import time
from pathlib import Path

from .adb import Adb, AdbError, redact_text
from .capture import handle_capture_cli, register_capture_cli
from .devices import (
    connect_wireless,
    enable_tcpip,
    list_devices,
    load_pool_config,
    pair_wireless,
    resolve_pool_lock_key,
)
from .displays import inventory, resolve_display, to_json
from .driving import (
    DRIVING_COMMANDS,
    DriveError,
    handle_driving_cli,
    register_driving_cli,
    resolve_coordinates,
    tap_xy,
)
from .exec_cmd import handle_exec_cli, refuse_before_resolve, usage_error as exec_usage_error
from .faults import handle_faults_cli, register_faults_cli
from .handoff import OWNER_HANDOFF_EXIT_CODE, WAIT_RESTORE, OwnerHandoff
from .journal import list_unresolved_journals
from .lock import (
    LockError,
    acquire_lock_with_wait,
    device_guard,
    device_lock_key,
    lock_status,
    reconcile_lock,
    release_lock,
    renew_lock,
    run_under_lock,
)
from .provisioning import handle_provisioning_cli, register_provisioning_cli
from .push_cmd import (
    handle_push_cli,
    refuse_before_resolve as refuse_push_before_resolve,
    usage_error as push_usage_error,
)
from .record import handle_record_cli, register_record_cli
from .registry import (
    EXIT_CODES,
    TYPED_SPECS_BY_PATH,
    CliDiagnostic,
    CliParseError,
    RegistryArgumentParser,
    begin_invocation_context,
    build_describe_payload,
    build_registry,
    build_result_envelope,
    end_invocation_context,
    has_json_flag_before_delimiter,
    parse_cli,
    record_invocation,
    register_typed_command,
)
from .sessions import Registry
from .ssim import handle_ssim_cli, register_ssim_cli
from .staging import handle_staging_cli, register_staging_cli
from .telemetry import handle_telemetry_cli, handle_telemetry_host_cli, register_telemetry_cli
from .vitals import handle_bench_cli, handle_vitals_cli, register_bench_cli, register_vitals_cli

DEFAULT_RUNS_DIR = "runs/phone-lab-runs"


def _resolve_treedump_jar(cli_val: str | None) -> Path | None:
    if cli_val:
        return Path(cli_val)
    env_val = os.environ.get("PHONELAB_TREEDUMP_JAR")
    if env_val:
        return Path(env_val)
    repo_jar = Path(__file__).resolve().parent.parent / "tools" / "treedump" / "build" / "treedump.jar"
    if repo_jar.is_file():
        return repo_jar
    return None


def _ms(start: float) -> int:
    return int((time.time() - start) * 1000)


def _add_fallback_flags(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--fallback-uiautomator",
        action="store_true",
        help="use `uiautomator dump` XML directly instead of treedump.jar",
    )
    group.add_argument(
        "--no-fallback",
        action="store_true",
        help="fail instead of falling back to `uiautomator dump` if treedump.jar is missing or fails to attach",
    )


class _FallbackDumper:
    """Try TreeDumper when jar exists and is not bypassed; fall back to UiautomatorDumper when allowed."""

    def __init__(
        self,
        adb: Adb,
        jar: Path | None,
        pkgs: tuple[str, ...],
        *,
        force_uiautomator: bool = False,
        allow_fallback: bool = True,
    ) -> None:
        self.adb = adb
        self.jar = jar
        self.pkgs = pkgs
        self.force_uiautomator = force_uiautomator
        self.allow_fallback = allow_fallback
        self._treedump = None
        self._using_uiautomator = False

    def start(self) -> None:
        from .tree import TreeDumper, TreeError

        if self.force_uiautomator or self.jar is None:
            if not self.allow_fallback and not self.force_uiautomator:
                raise TreeError("--treedump-jar (or PHONELAB_TREEDUMP_JAR) is required")
            self._using_uiautomator = True
            return

        dumper = TreeDumper(self.adb, self.jar, text_packages=self.pkgs, act_packages=self.pkgs)
        try:
            dumper.start()
            self._treedump = dumper
        except TreeError:
            dumper.stop()
            if not self.allow_fallback:
                raise
            self._using_uiautomator = True

    def tree(self, logical_id: int) -> dict:
        from .tree import TreeError
        from .uiautomator import UiautomatorDumper

        if self._using_uiautomator or self._treedump is None:
            return UiautomatorDumper(self.adb).tree(logical_id)
        try:
            reply = self._treedump.tree(logical_id)
            if not reply.get("ok") and self.allow_fallback:
                fallback = UiautomatorDumper(self.adb).tree(logical_id)
                if fallback.get("ok"):
                    return fallback
            return reply
        except TreeError:
            if not self.allow_fallback:
                raise
            self._using_uiautomator = True
            return UiautomatorDumper(self.adb).tree(logical_id)

    def stop(self) -> None:
        if self._treedump is not None:
            try:
                self._treedump.stop()
            finally:
                self._treedump = None


def _emit_json(payload: dict, adb: Adb | None = None) -> None:
    text = json.dumps(payload, indent=2)
    print(adb.redact(text) if adb is not None else redact_text(text))


def _emit_error(args: argparse.Namespace, message: str, *, code: int, adb: Adb | None = None, **extra: object) -> int:
    safe = adb.redact(message) if adb is not None else redact_text(message)
    if getattr(args, "json", False):
        payload = build_result_envelope(ok=False, exit_code=code, error=safe, **extra)
        _emit_json(payload, adb)
    else:
        print(f"error: {safe}", file=sys.stderr)
    return code


def run_marks(adb, dumper, args, device_dir: Path, display_lookup=None) -> tuple[int, dict]:
    """Tree + screencap of one logical display → overlay PNG and marks JSON. Returns (exit code, result)."""
    from .marks import render, select

    t0 = time.time()
    reply = dumper.tree(args.logical_id)
    tree_ms = _ms(t0)
    if not reply.get("ok"):
        return 1, {"ok": False, "error": adb.redact(str(reply.get("error", "tree failed"))),
                   "display_id": args.logical_id}
    marks = select(reply, include_system=args.include_system)

    t1 = time.time()
    displays = (display_lookup or inventory)(adb)
    match = [d for d in displays if d.logical_id == args.logical_id]
    if not match:
        return 1, {"ok": False, "error": f"no display with logical id {args.logical_id}", "display_id": args.logical_id}
    display = match[0]
    if display.state == "OFF":
        return 1, {"ok": False, "error": f"logical display {args.logical_id} is OFF", "display_id": args.logical_id}
    png = adb.screencap(display.sf_id)
    screencap_ms = _ms(t1)
    if png is None:
        return 1, {"ok": False, "error": "screencap returned no PNG", "display_id": args.logical_id}

    t2 = time.time()
    crop = 0 if args.no_crop else display.status_bar_px
    overlay = render(png, marks, crop_status_bar_px=crop)
    render_ms = _ms(t2)

    if args.out:
        out = Path(args.out)
    else:
        stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
        out = device_dir / "marks" / f"marks-{args.logical_id}-{stamp}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(overlay)
    result = {
        "ok": True, "display_id": args.logical_id, "sf_id": display.sf_id, "unique_id": display.unique_id,
        "include_system": bool(args.include_system), "crop_status_bar_px": crop,
        "count": len(marks), "marks": marks, "png": str(out),
        "timings_ms": {"tree": tree_ms, "tree_device": reply.get("cost_ms"), "screencap": screencap_ms,
                       "render": render_ms, "total": _ms(t0)},
    }
    out.with_suffix(".json").write_text(json.dumps(result, indent=2))
    result["json"] = str(out.with_suffix(".json"))
    return 0, result


def run_tap(adb, dumper, args, packages: tuple[str, ...]) -> tuple[int, dict]:
    """Fresh tree → resolve '#N' or ref → guard → `input -d <id> tap x y`. Exit 0 ok, 1 error, 3 refused."""
    from .marks import resolve, select

    t0 = time.time()
    reply = dumper.tree(args.logical_id)
    tree_ms = _ms(t0)
    base = {"display_id": args.logical_id, "target": args.target}
    if not reply.get("ok"):
        return 1, {"ok": False, **base, "error": adb.redact(str(reply.get("error", "tree failed")))}
    marks = select(reply, include_system=args.include_system)
    try:
        mark = resolve(marks, args.target)
    except ValueError as exc:
        return 1, {"ok": False, **base, "error": str(exc)}
    if mark is None:
        return 1, {"ok": False, **base, "error": f"{args.target} not found among {len(marks)} marks"}
    found = {"n": mark["n"], "ref": mark["ref"], "label": mark["label"], "tap": mark["tap"]}
    if args.expect_ref and mark["ref"] != args.expect_ref:
        return 3, {"ok": False, **base, **found, "refused": "stale",
                   "error": f"{args.target} is now ref {mark['ref']}, expected {args.expect_ref}; re-run marks"}
    if mark.get("package") not in packages:
        return 3, {"ok": False, **base, **found, "refused": "package",
                   "error": f"package {mark.get('package')!r} not allowed (add it with --app)"}
    t1 = time.time()
    adb.shell("input", "-d", str(args.logical_id), "tap", str(mark["tap"][0]), str(mark["tap"][1]))
    tap_ms = _ms(t1)
    return 0, {"ok": True, **base, **found, "timings_ms": {"tree": tree_ms, "tap": tap_ms, "total": _ms(t0)}}


def _exit_codes_epilog() -> str:
    lines = ["exit codes:"]
    for code, desc in EXIT_CODES.items():
        lines.append(f"  {code:>2}  {desc}")
    return "\n".join(lines)


def build_parser(*, raise_on_error: bool = False) -> argparse.ArgumentParser:
    parser = RegistryArgumentParser(
        prog="phonelab",
        description="phone-lab: watch and drive Android displays.",
        epilog=_exit_codes_epilog(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        raise_on_error=raise_on_error,
    )
    parser.add_argument("--describe", action="store_true", help="emit authoritative JSON CLI schema and exit")
    sub = parser.add_subparsers(dest="command", required=True)
    register_provisioning_cli(sub)
    device = argparse.ArgumentParser(add_help=False)
    device.add_argument("--serial", help="device serial; also read from ANDROID_SERIAL")
    device.add_argument("--model", help='pick the device by model name, e.g. "Pixel 10 Pro Fold"')
    device.add_argument("--device", help="pick the device by codename, product, model, or tag (e.g. lab-alpha)")
    device.add_argument("--allow-emulators", action="store_true",
                        help="let an emulator-* device be chosen implicitly (never the default on a shared machine)")
    device.add_argument("--wireless", action="store_true",
                        help="prefer wireless ADB transport when a device is attached over both USB and Wi-Fi")
    device.add_argument("--json", action="store_true", help="emit structured JSON output")
    device.add_argument("--lock-owner", "--owner", help="cooperative device lock owner identity")
    device.add_argument("--lock-dir", help="override cooperative device lock directory")
    device.add_argument("--no-lock", action="store_true", help="skip cooperative device lock and busy-process guard")

    register_typed_command(sub, TYPED_SPECS_BY_PATH[("devices",)], parents=[device])

    conn = sub.add_parser("connect", help="enable ADB over TCP/IP, pair, or connect wirelessly", parents=[device])
    conn.add_argument("target", nargs="?", help="wireless target host:port or TLS service name")
    conn.add_argument("--pair", metavar="CODE", help="pair with `target` using wireless debugging pairing code")
    conn.add_argument("--tcpip", action="store_true", help="enable ADB over TCP/IP on the resolved USB device")
    conn.add_argument("--port", type=int, default=5555, help="TCP port for --tcpip (default 5555)")

    lck = sub.add_parser("lock", help="manage cooperative device locks", parents=[])
    lck_sub = lck.add_subparsers(dest="lock_command", required=True)
    for lock_sub_name in ("status", "acquire", "renew", "release", "reconcile", "run"):
        register_typed_command(lck_sub, TYPED_SPECS_BY_PATH[("lock", lock_sub_name)], parents=[device])

    register_typed_command(sub, TYPED_SPECS_BY_PATH[("exec",)], parents=[device])
    register_typed_command(sub, TYPED_SPECS_BY_PATH[("push",)], parents=[device])
    register_typed_command(sub, TYPED_SPECS_BY_PATH[("inventory",)], parents=[device])
    register_typed_command(sub, TYPED_SPECS_BY_PATH[("tree",)], parents=[device])

    mk = sub.add_parser("marks", help="number the tap targets of a display; write an overlay PNG, print JSON",
                        parents=[device])
    mk.add_argument("logical_id", type=int, help="logical display id")
    mk.add_argument("--out", help="overlay PNG path (default runs/phone-lab-runs/<device-tag>/marks/...)")
    mk.add_argument("--include-system", action="store_true",
                    help="also mark system windows (status bar, navigation, IME); off by default")
    mk.add_argument("--no-crop", action="store_true", help="keep the status bar in the overlay")
    mk.add_argument("--treedump-jar", help="path to treedump.jar (or set PHONELAB_TREEDUMP_JAR)")
    mk.add_argument("--app", action="append", default=[], help="additional package name for text/act")
    mk.add_argument("--runs-dir", default=DEFAULT_RUNS_DIR)
    mk.add_argument("--device-tag", help="override the device tag (derived from model by default)")
    _add_fallback_flags(mk)

    register_typed_command(sub, TYPED_SPECS_BY_PATH[("tap",)], parents=[device])

    register_capture_cli(sub, device)
    register_record_cli(sub, device)
    register_ssim_cli(sub)
    register_driving_cli(sub, device)
    register_staging_cli(sub, device)

    srv = sub.add_parser("serve", help="run the live multi-display viewer", parents=[device])
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8791, help="0 picks a free port and prints it")
    srv.add_argument("--runs-dir", default=DEFAULT_RUNS_DIR)
    srv.add_argument("--device-tag", help="override the device tag (derived from model by default)")
    srv.add_argument("--max-height", type=int, default=1000, help="preview JPEG height cap")
    srv.add_argument("--driver", default=os.environ.get("PHONELAB_CUA_DRIVER"),
                     help="path to the cua-driver binary (or set PHONELAB_CUA_DRIVER)")
    srv.add_argument("--treedump-jar", help="path to treedump.jar (or set PHONELAB_TREEDUMP_JAR)")
    srv.add_argument("--app", action="append", default=[], help="additional package name for text/act")
    srv.add_argument("--stream-human", action="store_true",
                     help="stream the human display (logical 0) with screenrecord h264 instead of screencap; "
                          "opt-in, needs ffmpeg on PATH")
    srv.add_argument("--stream-bitrate", type=int, default=4_000_000, help="screenrecord --bit-rate")
    srv.add_argument("--stream-max-fps", type=float, default=5.0, help="cap on delivered stream frames per second")

    trc = sub.add_parser("trace", help="browse recorded runs and diffs")
    trc.add_argument("--host", default="127.0.0.1")
    trc.add_argument("--port", type=int, default=8792)
    trc.add_argument("--runs-dir", default=DEFAULT_RUNS_DIR)
    trc.add_argument("--json", action="store_true", help="emit structured JSON output")

    cua = sub.add_parser("cua", help="cua-driver helpers")
    cua_sub = cua.add_subparsers(dest="cua_command", required=True)
    demo = cua_sub.add_parser("demo", help="drive the synthetic fixture on a Cua display", parents=[device])
    demo.add_argument("--driver", default=os.environ.get("PHONELAB_CUA_DRIVER"),
                      help="path to the cua-driver binary (or set PHONELAB_CUA_DRIVER)")
    demo.add_argument("--duration", type=int, default=300, help="seconds to keep the session alive")
    demo.add_argument("--tap-every", type=float, default=8.0, help="seconds between increment taps")
    demo.add_argument("--no-taps", action="store_true")
    demo.add_argument("--runs-dir", default=DEFAULT_RUNS_DIR)
    demo.add_argument("--device-tag", help="override the device tag (derived from model by default)")

    trail = sub.add_parser("trail", help="record and replay trails")
    trail_sub = trail.add_subparsers(dest="trail_command", required=True)

    rec = trail_sub.add_parser("record", help="record a trail from a script", parents=[device])
    rec.add_argument("script", help="path to script file or - for stdin")
    rec.add_argument("--name", required=True, help="trail name")
    rec.add_argument("--driver", default=os.environ.get("PHONELAB_CUA_DRIVER"),
                     help="path to the cua-driver binary (or set PHONELAB_CUA_DRIVER)")
    rec.add_argument("--treedump-jar", help="path to treedump.jar (or set PHONELAB_TREEDUMP_JAR)")
    rec.add_argument("--runs-dir", default=DEFAULT_RUNS_DIR)
    rec.add_argument("--device-tag", help="override the device tag (derived from model by default)")
    rec.add_argument("--trails-dir", help="override trails destination directory")
    rec.add_argument("--agent-only", action="store_true", help="skip human display capture")
    rec.add_argument("--cua-size", help="Cua display WIDTHxHEIGHT (driver default 1080x1920)")
    rec.add_argument("--cua-density", type=int, help="Cua display density dpi (driver default 320)")
    rec.add_argument("--app", action="append", default=[], help="additional package name for text/act")

    rep = trail_sub.add_parser("replay", help="replay a trail", parents=[device])
    rep.add_argument("trail", help="path to trail.json")
    rep.add_argument("--times", type=int, default=1, help="number of times to replay")
    rep.add_argument("--source-run-id", help="recording run id this replay came from")
    rep.add_argument("--continue-on-fail", action="store_true", help="keep running steps after a failure")
    rep.add_argument("--driver", default=os.environ.get("PHONELAB_CUA_DRIVER"),
                     help="path to the cua-driver binary (or set PHONELAB_CUA_DRIVER)")
    rep.add_argument("--treedump-jar", help="path to treedump.jar (or set PHONELAB_TREEDUMP_JAR)")
    rep.add_argument("--runs-dir", default=DEFAULT_RUNS_DIR)
    rep.add_argument("--device-tag", help="override the device tag (derived from model by default)")
    rep.add_argument("--agent-only", action="store_true", help="skip human display capture")
    rep.add_argument("--cua-size", help="Cua display WIDTHxHEIGHT (driver default 1080x1920)")
    rep.add_argument("--cua-density", type=int, help="Cua display density dpi (driver default 320)")
    rep.add_argument("--app", action="append", default=[], help="additional package name for text/act")
    rep.add_argument(
        "--max-heal-px",
        type=int,
        default=120,
        help="self-heal a missing ref within this many px (0 = only in place)",
    )

    register_vitals_cli(sub, device)
    register_bench_cli(sub, device)
    register_faults_cli(sub, device)
    register_telemetry_cli(sub, device)

    return parser


def _resolve_adb(args: argparse.Namespace) -> Adb:
    return Adb(
        args.serial,
        model=args.model,
        allow_emulators=args.allow_emulators,
        device=args.device,
        wireless=args.wireless,
    ).resolve()


def _handle_devices(args: argparse.Namespace) -> int:
    adb_only = bool(getattr(args, "adb_only", False))
    show_pool = bool(getattr(args, "pool", False))
    try:
        records = list_devices(
            allow_emulators=True,
            prefer_wireless=args.wireless,
            include_fastboot=not adb_only,
            include_pool=not adb_only,
            pool_config=getattr(args, "pool_config", None),
            host=getattr(args, "host", None),
        )
    except AdbError as exc:
        return _emit_error(args, str(exc), code=2)

    if args.model:
        from .adb import normalize_model
        records = [r for r in records if normalize_model(r.model) == normalize_model(args.model)]
    if args.device:
        from .devices import match_device
        records = match_device(records, args.device)

    public_list = [r.to_public_dict() for r in records]
    lock_dir = getattr(args, "lock_dir", None)
    for rec, item in zip(records, public_list):
        rec_key = rec.lock_key or rec.codename or rec.tag
        unresolved = list_unresolved_journals(lock_dir, rec_key)
        has_unresolved = bool(unresolved)
        wait_restore = any(j.get("status") == "wait_restore" for j in unresolved)
        if show_pool:
            st = lock_status(rec_key, lock_dir=lock_dir)
            item["locked"] = st["locked"]
            item["quarantined"] = st["quarantined"]
            item["lock_owner"] = st["lock"].get("owner") if st["locked"] and st["lock"] else None
            item["workload"] = st["lock"].get("workload") if st["locked"] and st["lock"] else None
            item["unresolved_journal"] = has_unresolved
            item["unresolved_journals"] = unresolved
            item["wait_restore"] = wait_restore
            item["handoff_code"] = WAIT_RESTORE if wait_restore else None
        elif has_unresolved:
            item["unresolved_journal"] = True
            item["unresolved_journals"] = unresolved
            item["wait_restore"] = wait_restore
            item["handoff_code"] = WAIT_RESTORE if wait_restore else None

    if args.json:
        _emit_json({"ok": True, "count": len(public_list), "devices": public_list})
    elif not public_list:
        print("no devices attached")
    else:
        for item in public_list:
            codename = f" codename={item['codename']}" if item["codename"] else ""
            host_s = f" host={item['host']}" if item.get("host") else ""
            mode_s = f" mode={item['mode']}" if item.get("mode") and item["mode"] != "adb" else ""
            online_s = " offline" if not item.get("online", True) else ""
            lock_s = ""
            if show_pool:
                if item.get("wait_restore"):
                    lock_s = " [WAIT_RESTORE]"
                elif item.get("unresolved_journal"):
                    lock_s = " [unresolved_journal]"
                elif item.get("quarantined"):
                    lock_s = " [quarantined]"
                elif item.get("locked"):
                    lock_s = f" [locked:{item.get('lock_owner') or '?'}]"
                else:
                    lock_s = " [free]"
            elif item.get("wait_restore"):
                lock_s = " [WAIT_RESTORE]"
            elif item.get("unresolved_journal"):
                lock_s = " [unresolved_journal]"
            print(
                f"{item['tag']}  {item['model']} ({item['kind']}, {','.join(item['transports'])})"
                f"{codename}{mode_s}{host_s}{online_s}{lock_s} id={item['hardware_id']}"
            )
    return 0


def _handle_connect(args: argparse.Namespace) -> int:
    if not args.tcpip and not args.target:
        return _emit_error(args, "specify a wireless target or --tcpip", code=2)
    if args.pair and not args.target:
        return _emit_error(args, "--pair requires a target host:port", code=2)

    results: list[dict] = []
    adb: Adb | None = None
    try:
        if args.tcpip:
            adb = _resolve_adb(args)
            results.append(enable_tcpip(adb, port=args.port))
        if args.pair:
            results.append(pair_wireless(args.target, args.pair))
        elif args.target:
            results.append(connect_wireless(args.target))
    except AdbError as exc:
        return _emit_error(args, str(exc), code=2, adb=adb)

    payload = results[0] if len(results) == 1 else {"ok": True, "steps": results}
    if args.json:
        _emit_json(payload, adb)
    else:
        for step in results:
            print(step.get("message", "ok"))
    return 0


def _emit_handoff(
    args: argparse.Namespace,
    exc: OwnerHandoff,
    *,
    adb: Adb | None = None,
    command: str | None = None,
) -> int:
    if getattr(args, "json", False):
        _emit_json(exc.to_payload(command=command), adb)
    else:
        print(exc.format_text(), file=sys.stderr)
    return OWNER_HANDOFF_EXIT_CODE


def _emit_lock_error(args: argparse.Namespace, exc: LockError, adb: Adb | None = None) -> int:
    extra: dict[str, object] = {"reason": exc.reason}
    if exc.retryable is not None:
        extra["retryable"] = exc.retryable
    if exc.suggestion is not None:
        extra["suggestion"] = exc.suggestion
    if exc.next_action is not None:
        extra["next_action"] = exc.next_action
    if exc.holder is not None:
        extra["holder"] = exc.holder
    if exc.waited_ms is not None:
        extra["waited_ms"] = exc.waited_ms
    code = getattr(exc, "exit_code", 4)
    return _emit_error(args, str(exc), code=code, adb=adb, **extra)


def _strip_lock_secret_fields(payload: dict) -> dict:
    return {k: v for k, v in payload.items() if k not in ("lease_token", "token", "token_sha256")}


def _handle_lock(args: argparse.Namespace) -> int:
    adb: Adb | None = None
    pool_config = getattr(args, "pool_config", None)
    device_key_arg = getattr(args, "device_key", None)
    has_selector = bool(args.serial or args.model or args.device)
    if device_key_arg and has_selector:
        return _emit_error(
            args,
            "--device-key cannot be combined with --device, --model, or --serial",
            code=2,
            reason="ambiguous_selector",
            retryable=False,
            next_action="pass either --device-key or one device selector, not both",
        )
    try:
        pool_host = load_pool_config(pool_config).host
    except AdbError:
        pool_host = ""
    try:
        if device_key_arg:
            key = device_lock_key(device_key_arg)
        else:
            try:
                adb = _resolve_adb(args)
                key = device_lock_key(adb)
            except AdbError as exc:
                if "ambiguous" in str(exc).casefold() or not args.device:
                    raise
                pool_key = resolve_pool_lock_key(args.device, pool_config=pool_config)
                if not pool_key:
                    raise
                key = device_lock_key(pool_key)
    except AdbError as exc:
        reason = "ambiguous_selector" if "ambiguous" in str(exc).casefold() or "authorized" in str(exc).casefold() else "device_error"
        return _emit_error(args, str(exc), code=2, adb=adb, reason=reason, retryable=False)

    owner = args.lock_owner
    lock_dir = getattr(args, "lock_dir", None)
    try:
        if args.lock_command == "status":
            res = lock_status(key, lock_dir=lock_dir, pool_host=pool_host or None)
            if pool_host:
                res["host"] = pool_host
            if args.json:
                _emit_json({"ok": True, **res}, adb)
            else:
                state = "quarantined" if res["quarantined"] else ("locked" if res["locked"] else "unlocked")
                detail = (
                    f" reason={res.get('quarantine_reason')}"
                    if res["quarantined"] and res.get("quarantine_reason")
                    else (f" owner={res['lock'].get('owner')}" if res["locked"] and res["lock"] else "")
                )
                holder = res.get("holder") if isinstance(res.get("holder"), dict) else None
                if res["locked"] and holder:
                    if holder.get("stage"):
                        detail += f" stage={holder['stage']}"
                    if holder.get("eta_source") == "expected_finish":
                        eta_s = holder.get("eta_s")
                        overrun_s = holder.get("eta_overrun_s")
                        if isinstance(eta_s, (int, float)) and eta_s > 0:
                            detail += f" eta={eta_s:g}s"
                        elif isinstance(overrun_s, (int, float)):
                            detail += f" overrun={overrun_s:g}s"
                    elif isinstance(holder.get("eta_s"), (int, float)):
                        detail += f" eta={holder['eta_s']:g}s"
                journal_note = ""
                if res.get("wait_restore"):
                    journal_note = f" [WAIT_RESTORE journals={len(res.get('unresolved_journals') or [])}]"
                elif res.get("unresolved_journal"):
                    journal_note = f" [unresolved_journal count={len(res.get('unresolved_journals') or [])}]"
                print(f"{res['device']}: {state}{detail}{journal_note}")
            return 0
        if args.lock_command == "acquire":
            eff_owner = owner or f"phonelab-{os.getpid()}"
            is_session = bool(getattr(args, "session", False))
            start_token = getattr(args, "process_start_token", None)
            if start_token and args.pid is None:
                return _emit_error(
                    args,
                    "--process-start-token requires --pid",
                    code=2,
                    adb=adb,
                    reason="usage_error",
                    retryable=False,
                    next_action="pass --pid for the process that --process-start-token identifies",
                )
            lock_info = acquire_lock_with_wait(
                key,
                owner=eff_owner,
                ttl_s=args.ttl,
                lock_dir=lock_dir,
                command="lock acquire",
                force=args.force,
                pid=args.pid,
                track_pid=False,
                wait_timeout_s=args.wait_timeout,
                pool_host=pool_host or None,
                process_start_token=start_token,
                workload=getattr(args, "workload", None),
                stage=getattr(args, "stage", None),
                eta_s=getattr(args, "eta_s", None),
                session=is_session,
                adb=adb,
                pool_config=pool_config,
            )
            safe_info = _strip_lock_secret_fields(lock_info)
            if args.json:
                _emit_json({"ok": True, "lock": safe_info}, adb)
            else:
                sess_note = f" session_journal={safe_info['session_journal_id']}" if safe_info.get("session_journal_id") else ""
                print(f"{safe_info['device']}: acquired by {safe_info['owner']} until {safe_info['expires_at']}{sess_note}")
            return 0
        if args.lock_command == "renew":
            lock_info = renew_lock(
                key,
                owner=owner,
                ttl_s=args.ttl,
                lock_dir=lock_dir,
                pool_host=pool_host or None,
                workload=getattr(args, "workload", None),
                stage=getattr(args, "stage", None),
                eta_s=getattr(args, "eta_s", None),
            )
            safe_info = _strip_lock_secret_fields(lock_info)
            if args.json:
                _emit_json({"ok": True, "lock": safe_info}, adb)
            else:
                print(f"{safe_info['device']}: renewed for {safe_info['owner']} until {safe_info['expires_at']}")
            return 0
        if args.lock_command == "release":
            res = release_lock(key, owner=owner, lock_dir=lock_dir, force=args.force, adb=adb)
            if args.json:
                _emit_json({"ok": True, **res}, adb)
            else:
                state = "released" if res["released"] else f"not released ({res.get('reason', 'unknown')})"
                print(f"{res['device']}: {state}")
            return 0
        if args.lock_command == "reconcile":
            res = reconcile_lock(
                key,
                owner=owner or "",
                reason=args.reason,
                lock_dir=lock_dir,
                adb=adb,
                pool_config=pool_config,
            )
            if args.json:
                _emit_json({"ok": True, **res}, adb)
            else:
                print(f"{res['device']}: reconciled by {res['owner']} ({res['reason']})")
            return 0
        if args.lock_command == "run":
            raw_cmd = list(getattr(args, "run_cmd", None) or [])
            if raw_cmd and raw_cmd[0] == "--":
                raw_cmd = raw_cmd[1:]
            if not raw_cmd:
                return _emit_error(
                    args,
                    "lock run requires a command after --",
                    code=2,
                    adb=adb,
                    reason="invalid_command",
                    retryable=False,
                    next_action="pass the child command after `--`, e.g. `phonelab lock run --device <dev> -- <cmd>`",
                )
            res = run_under_lock(
                key,
                raw_cmd,
                owner=owner,
                lock_dir=lock_dir,
                ttl_s=args.ttl,
                wait_timeout_s=args.wait_timeout,
                heartbeat_interval_s=args.heartbeat_interval,
                grace_s=args.grace_s,
                workload=getattr(args, "workload", None),
                stage=getattr(args, "stage", None),
                eta_s=getattr(args, "eta_s", None),
                pool_host=pool_host or None,
                stdout=sys.stderr if args.json else None,
                require_lab_role=True,
                pool_config=pool_config,
                device_selector=args.device or args.model,
                device_serial=args.serial or (adb.serial if adb is not None else None),
                adb=adb,
            )
            if args.json:
                _emit_json(res, adb)
            elif res.get("handoff"):
                ho = res["handoff"]
                print(
                    f"handoff: {ho.get('handoff_code')} (exit {OWNER_HANDOFF_EXIT_CODE})\n"
                    f"device: {ho.get('device')}\n"
                    f"reason: {ho.get('explanation')}\n"
                    f"resume: {ho.get('resume_instruction')}",
                    file=sys.stderr,
                )
            return int(res["exit_code"])
    except OwnerHandoff as exc:
        return _emit_handoff(args, exc, adb=adb, command=f"lock {args.lock_command}")
    except LockError as exc:
        return _emit_lock_error(args, exc, adb=adb)
    return 2


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    t0 = time.monotonic()
    operation = "unknown"
    evidence_class = "meta"
    rc: int | None = None
    parser = build_parser(raise_on_error=True)
    registry = build_registry(parser)
    inv_token = begin_invocation_context()
    try:
        try:
            args, _flags, cmd_path = parse_cli(parser, raw_argv)
        except CliParseError as exc:
            diag = exc.diagnostic or CliDiagnostic(error=str(exc), reason="usage_error", retryable=False)
            operation = "unknown"
            evidence_class = "meta"
            rc = diag.exit_code
            if has_json_flag_before_delimiter(raw_argv):
                _emit_json(diag.to_envelope())
            else:
                print(diag.format_text(), file=sys.stderr)
            return rc

        if cmd_path == ("describe",):
            from .provenance import collect_runtime_provenance

            operation = "describe"
            evidence_class = "meta"
            payload = {
                **build_describe_payload(parser),
                "runtime_provenance": collect_runtime_provenance(redact_paths=False),
            }
            _emit_json(payload)
            rc = 0
            return rc

        assert args is not None
        spec = registry.get(cmd_path)
        if spec is not None:
            operation = spec.name
            evidence_class = spec.evidence_class

        rc = _dispatch(args)
        return rc
    finally:
        inv_lease_wait_ms, inv_outcome, inv_evidence_class = end_invocation_context(inv_token)
        if rc is not None:
            record_invocation(
                operation=operation,
                exit_code=rc,
                duration_ms=int((time.monotonic() - t0) * 1000),
                lease_wait_ms=inv_lease_wait_ms,
                evidence_class=inv_evidence_class or evidence_class,
                outcome=inv_outcome,
            )


def _dispatch(args: argparse.Namespace) -> int:
    if args.command in ("fastboot", "provision-android", "patch-init-boot"):
        try:
            receipt = handle_provisioning_cli(args)
        except (AdbError, ValueError) as exc:
            return _emit_error(args, str(exc), code=2)
        except OSError as exc:
            return _emit_error(args, f"file operation failed: {exc.strerror}", code=1)
        _emit_json({"ok": True, "command": args.command, "dry_run": args.dry_run, **receipt})
        return 0
    if args.command == "devices":
        return _handle_devices(args)
    if args.command == "connect":
        return _handle_connect(args)
    if args.command == "lock":
        return _handle_lock(args)
    if args.command == "trace":
        from .trace import serve_trace
        serve_trace(args.host, args.port, Path(args.runs_dir))
        return 0
    if args.command == "ssim":
        return handle_ssim_cli(args)
    if args.command == "faults" and getattr(args, "faults_command", None) == "diff":
        return handle_faults_cli(None, args)
    if args.command == "telemetry":
        host_rc = handle_telemetry_host_cli(args)
        if host_rc is not None:
            return host_rc
    if args.command == "tap":
        has_coord = (args.xy is not None) or (args.pct is not None)
        if has_coord:
            if args.xy is not None and args.pct is not None:
                return _emit_error(args, "pass only one of --xy or --pct", code=2)
            if args.target is not None:
                return _emit_error(args, "cannot combine positional target with --xy/--pct", code=2)
        else:
            if args.logical_id is None or args.target is None:
                return _emit_error(args, "tap requires `<logical_id> <target>` or `--xy`/`--pct`", code=2)
    if args.command == "exec":
        problem = exec_usage_error(args)
        if problem:
            return _emit_error(args, problem, code=2, command="exec", reason="invalid_argument", retryable=False)
        refused = refuse_before_resolve(args)
        if refused is not None:
            return refused
    if args.command == "push":
        problem = push_usage_error(args)
        if problem:
            return _emit_error(args, problem, code=2, command="push", reason="invalid_argument", retryable=False)
        refused = refuse_push_before_resolve(args)
        if refused is not None:
            return refused
    if args.command == "cua" and not args.driver:
        return _emit_error(args, "--driver PATH (or PHONELAB_CUA_DRIVER) is required", code=2)
    if args.command == "trail":
        driver_val = getattr(args, "driver", None) or os.environ.get("PHONELAB_CUA_DRIVER")
        if not driver_val:
            return _emit_error(args, "--driver PATH (or PHONELAB_CUA_DRIVER) is required", code=2)
        jar = _resolve_treedump_jar(getattr(args, "treedump_jar", None))
        if not jar:
            return _emit_error(args, "--treedump-jar (or PHONELAB_TREEDUMP_JAR) is required", code=2)

    try:
        adb = _resolve_adb(args)
    except AdbError as exc:
        return _emit_error(args, str(exc), code=2)

    if not getattr(adb, "lock_key", None):
        adb.lock_key = device_lock_key(adb)
    tag = getattr(args, "device_tag", None) or adb.tag
    adb.tag = tag
    runs_root = Path(getattr(args, "runs_dir", DEFAULT_RUNS_DIR))
    device_dir = runs_root / tag
    registry = Registry(runs_root, tag)

    if args.command == "exec":
        try:
            return handle_exec_cli(adb, args)
        except AdbError as exc:
            return _emit_error(args, str(exc), code=1, adb=adb, command="exec", reason="adb_error", retryable=False)
    if args.command == "push":
        try:
            return handle_push_cli(adb, args)
        except AdbError as exc:
            return _emit_error(args, str(exc), code=1, adb=adb, command="push", reason="adb_error", retryable=False)
    if args.command == "inventory":
        displays = [to_json(d) for d in inventory(adb)]
        if args.json:
            _emit_json({"ok": True, "device": adb.tag, "displays": displays}, adb)
        else:
            print(adb.redact(json.dumps(displays, indent=2)))
        return 0
    if args.command == "capture":
        try:
            return handle_capture_cli(args, adb, device_dir)
        except OwnerHandoff as exc:
            return _emit_handoff(args, exc, adb=adb, command="capture")
    if args.command == "record":
        try:
            return handle_record_cli(args, adb, device_dir)
        except OwnerHandoff as exc:
            return _emit_handoff(args, exc, adb=adb, command="record")
    if args.command in DRIVING_COMMANDS or args.command in ("stage-driver", "pull", "rm-staged"):
        handler = handle_driving_cli if args.command in DRIVING_COMMANDS else handle_staging_cli
        try:
            with device_guard(
                adb,
                owner=args.lock_owner,
                lock_dir=args.lock_dir,
                command=args.command,
                no_lock=args.no_lock,
            ):
                rc = handler(args, adb, device_dir)
                return rc if rc is not None else 2
        except OwnerHandoff as exc:
            return _emit_handoff(args, exc, adb=adb, command=args.command)
        except LockError as exc:
            return _emit_lock_error(args, exc, adb=adb)
    staging_rc = handle_staging_cli(args, adb, device_dir)
    if staging_rc is not None:
        return staging_rc
    if args.command == "tap" and (args.xy is not None or args.pct is not None):
        try:
            with device_guard(
                adb,
                owner=args.lock_owner,
                lock_dir=args.lock_dir,
                command="tap",
                no_lock=args.no_lock,
            ):
                selector = args.display if args.display is not None else (
                    args.logical_id if args.logical_id is not None else "active"
                )
                displays = inventory(adb)
                target_disp = resolve_display(displays, selector)
                x, y = resolve_coordinates(target_disp, xy=args.xy, pct=args.pct)
                if target_disp.logical_id is None:
                    raise DriveError(f"display {target_disp.name!r} has no logical_id")
                res = tap_xy(adb, x, y, logical_id=int(target_disp.logical_id))
                print(adb.redact(json.dumps(res, indent=2)))
                return 0
        except OwnerHandoff as exc:
            return _emit_handoff(args, exc, adb=adb, command="tap")
        except LockError as exc:
            return _emit_lock_error(args, exc, adb=adb)
        except (DriveError, ValueError, AdbError) as exc:
            return _emit_error(args, str(exc), code=1, adb=adb)
    if args.command == "tree":
        jar = _resolve_treedump_jar(args.treedump_jar)
        allow_fb = not getattr(args, "no_fallback", False)
        force_uia = bool(getattr(args, "fallback_uiautomator", False))
        if not jar and not allow_fb and not force_uia:
            return _emit_error(args, "--treedump-jar (or PHONELAB_TREEDUMP_JAR) is required", code=2, adb=adb)
        from .tree import TreeError, packages_with
        from .refs import assign_refs
        try:
            pkgs = packages_with(args.app)
        except TreeError as exc:
            return _emit_error(args, str(exc), code=2, adb=adb)
        dumper = _FallbackDumper(adb, jar, pkgs, force_uiautomator=force_uia, allow_fallback=allow_fb)
        try:
            dumper.start()
            reply = dumper.tree(args.logical_id)
            if reply.get("ok") and "refs" not in reply:
                assign_refs(reply)
            print(adb.redact(json.dumps(reply, indent=2)))
            return 0 if reply.get("ok") else 1
        except TreeError as exc:
            return _emit_error(args, str(exc), code=1, adb=adb)
        finally:
            dumper.stop()
    if args.command in ("marks", "tap"):
        jar = _resolve_treedump_jar(args.treedump_jar)
        allow_fb = not getattr(args, "no_fallback", False)
        force_uia = bool(getattr(args, "fallback_uiautomator", False))
        if not jar and not allow_fb and not force_uia:
            return _emit_error(args, "--treedump-jar (or PHONELAB_TREEDUMP_JAR) is required", code=2, adb=adb)
        from .tree import TreeError, packages_with
        try:
            pkgs = packages_with(args.app)
        except TreeError as exc:
            return _emit_error(args, str(exc), code=2, adb=adb)
        dumper = _FallbackDumper(adb, jar, pkgs, force_uiautomator=force_uia, allow_fallback=allow_fb)
        try:
            if args.command == "marks":
                dumper.start()
                code, result = run_marks(adb, dumper, args, device_dir)
            else:
                with device_guard(
                    adb,
                    owner=args.lock_owner,
                    lock_dir=args.lock_dir,
                    command="tap",
                    no_lock=args.no_lock,
                ):
                    dumper.start()
                    code, result = run_tap(adb, dumper, args, pkgs)
            print(adb.redact(json.dumps(result, indent=2)))
            return code
        except OwnerHandoff as exc:
            return _emit_handoff(args, exc, adb=adb, command=args.command)
        except LockError as exc:
            return _emit_lock_error(args, exc, adb=adb)
        except (TreeError, AdbError) as exc:
            return _emit_error(args, str(exc), code=1, adb=adb)
        finally:
            dumper.stop()
    if args.command == "serve":
        from .server import serve

        def _terminate(signum, frame):  # `kill <pid>` must stop the device-side treedump process too
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, _terminate)
        jar = _resolve_treedump_jar(args.treedump_jar)
        driver = Path(args.driver) if args.driver else None
        rc = serve(adb, registry, args.host, args.port, device_dir, args.max_height,
                   driver=driver, treedump_jar=jar, stream_human=args.stream_human,
                   stream_bitrate=args.stream_bitrate, stream_max_fps=args.stream_max_fps,
                   apps=args.app)
        if args.json:
            _emit_json({"ok": rc == 0, "command": "serve", "device": adb.tag, "exit_code": rc}, adb)
        return rc
    if args.command == "cua":
        from .cua import CuaDriver, demo as run_demo

        def _terminate(signum, frame):  # let `kill <pid>` stop the session cleanly
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, _terminate)
        try:
            with device_guard(
                adb,
                owner=args.lock_owner,
                lock_dir=args.lock_dir,
                command="cua demo",
                no_lock=args.no_lock,
            ):
                if args.json:
                    with contextlib.redirect_stdout(sys.stderr):
                        rc = run_demo(adb, CuaDriver(adb, Path(args.driver)), registry,
                                      args.duration, args.tap_every, not args.no_taps)
                    _emit_json({"ok": rc == 0, "command": "cua demo", "device": adb.tag, "exit_code": rc}, adb)
                    return rc
                return run_demo(adb, CuaDriver(adb, Path(args.driver)), registry,
                                args.duration, args.tap_every, not args.no_taps)
        except OwnerHandoff as exc:
            return _emit_handoff(args, exc, adb=adb, command="cua demo")
        except LockError as exc:
            return _emit_lock_error(args, exc, adb=adb)
    if args.command == "trail":
        from .replay import AdbBackend, record, replay

        def _terminate(signum, frame):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, _terminate)

        driver_val = getattr(args, "driver", None) or os.environ.get("PHONELAB_CUA_DRIVER")
        jar = _resolve_treedump_jar(getattr(args, "treedump_jar", None))
        backend = AdbBackend(adb, Path(driver_val), jar)  # type: ignore
        trails_dir = Path(args.trails_dir) if getattr(args, "trails_dir", None) else device_dir / "trails"

        try:
            with device_guard(
                adb,
                owner=args.lock_owner,
                lock_dir=args.lock_dir,
                command=f"trail {args.trail_command}",
                no_lock=args.no_lock,
            ):
                if args.trail_command == "record":
                    if args.script == "-":
                        script_text = sys.stdin.read()
                    else:
                        script_text = Path(args.script).read_text()
                    if args.json:
                        with contextlib.redirect_stdout(sys.stderr):
                            rc = record(
                                backend,
                                registry,
                                device_dir,
                                trails_dir,
                                args.name,
                                script_text,
                                capture_human=not args.agent_only,
                                cua_size=args.cua_size,
                                cua_density=args.cua_density,
                                apps=getattr(args, "app", []),
                            )
                        _emit_json(
                            {"ok": rc == 0, "command": "trail record", "name": args.name,
                             "device": adb.tag, "exit_code": rc},
                            adb,
                        )
                        return rc
                    return record(
                        backend,
                        registry,
                        device_dir,
                        trails_dir,
                        args.name,
                        script_text,
                        capture_human=not args.agent_only,
                        cua_size=args.cua_size,
                        cua_density=args.cua_density,
                        apps=getattr(args, "app", []),
                    )
                if args.trail_command == "replay":
                    if args.json:
                        with contextlib.redirect_stdout(sys.stderr):
                            rc = replay(
                                backend,
                                registry,
                                device_dir,
                                Path(args.trail),
                                times=args.times,
                                source_run_id=args.source_run_id,
                                capture_human=not args.agent_only,
                                stop_on_fail=not args.continue_on_fail,
                                max_heal_px=args.max_heal_px,
                                cua_size=args.cua_size,
                                cua_density=args.cua_density,
                                apps=getattr(args, "app", []),
                            )
                        _emit_json(
                            {"ok": rc == 0, "command": "trail replay", "trail": str(args.trail),
                             "device": adb.tag, "exit_code": rc},
                            adb,
                        )
                        return rc
                    return replay(
                        backend,
                        registry,
                        device_dir,
                        Path(args.trail),
                        times=args.times,
                        source_run_id=args.source_run_id,
                        capture_human=not args.agent_only,
                        stop_on_fail=not args.continue_on_fail,
                        max_heal_px=args.max_heal_px,
                        cua_size=args.cua_size,
                        cua_density=args.cua_density,
                        apps=getattr(args, "app", []),
                    )
        except OwnerHandoff as exc:
            return _emit_handoff(args, exc, adb=adb, command=f"trail {args.trail_command}")
        except LockError as exc:
            return _emit_lock_error(args, exc, adb=adb)
        except Exception as exc:
            return _emit_error(args, str(exc), code=1, adb=adb)
    if args.command == "vitals":
        return handle_vitals_cli(adb, args)
    if args.command == "bench":
        return handle_bench_cli(adb, args)
    if args.command == "faults":
        return handle_faults_cli(adb, args)
    if args.command == "telemetry":
        return handle_telemetry_cli(adb, args, device_dir=device_dir)
    return 2


if __name__ == "__main__":
    sys.exit(main())
