"""CLI: `python3 -m phonelab devices | connect | lock | inventory | vitals | bench | faults | telemetry | capture | record | ssim | tree | marks | tap | double-tap | drag | swipe | key | launch | force-stop | dismiss-modals | stage-driver | pull | rm-staged | check-maps | verify-apk | serve | cua demo | trace | trail`."""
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
from .faults import handle_faults_cli, register_faults_cli
from .lock import (
    LockError,
    acquire_lock,
    device_guard,
    device_lock_key,
    lock_status,
    reconcile_lock,
    release_lock,
    renew_lock,
)
from .provisioning import handle_provisioning_cli, register_provisioning_cli
from .record import handle_record_cli, register_record_cli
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
        payload: dict[str, object] = {"ok": False, "error": safe, "exit_code": code}
        payload.update(extra)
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="phonelab", description="phone-lab: watch and drive Android displays.")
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

    devs = sub.add_parser("devices", help="list attached devices (ADB, fastboot, and configured SSH pool)",
                          parents=[device])
    devs.add_argument("--pool", action="store_true",
                      help="include lock/quarantine state per device for pool scheduling")
    devs.add_argument("--adb-only", action="store_true",
                      help="only query ADB (skip fastboot and configured SSH pool entries)")
    devs.add_argument("--pool-config", help="override pool config path (default ~/.config/phonelab/pool.json)")
    devs.add_argument("--host", help="override host tag attached to listed pool entries")

    conn = sub.add_parser("connect", help="enable ADB over TCP/IP, pair, or connect wirelessly", parents=[device])
    conn.add_argument("target", nargs="?", help="wireless target host:port or TLS service name")
    conn.add_argument("--pair", metavar="CODE", help="pair with `target` using wireless debugging pairing code")
    conn.add_argument("--tcpip", action="store_true", help="enable ADB over TCP/IP on the resolved USB device")
    conn.add_argument("--port", type=int, default=5555, help="TCP port for --tcpip (default 5555)")

    lck = sub.add_parser("lock", help="manage cooperative device locks", parents=[])
    lck_sub = lck.add_subparsers(dest="lock_command", required=True)
    lck_status = lck_sub.add_parser("status", help="show lock and quarantine state", parents=[device])
    lck_status.add_argument("--device-key", help="explicit lock key (skip device resolution)")
    lck_status.add_argument("--pool-config", help="override pool config path for fastboot/SSH alias lookup")

    lck_acq = lck_sub.add_parser("acquire", help="acquire a cooperative device lock", parents=[device])
    lck_acq.add_argument("--ttl", type=float, default=1800.0, help="lock TTL in seconds (default 1800)")
    lck_acq.add_argument("--workload", help="optional workload domain (e.g. gpu, edgetpu, freesched)")
    lck_acq.add_argument("--pid", type=int, help="holder PID to monitor on this host (new locks default to parent PID)")
    lck_acq.add_argument("--process-start-token", help="optional holder process start token")
    lck_acq.add_argument("--force", action="store_true", help="override an existing live lock")
    lck_acq.add_argument("--device-key", help="explicit lock key (skip device resolution)")
    lck_acq.add_argument("--pool-config", help="override pool config path for fastboot/SSH alias lookup")

    lck_ren = lck_sub.add_parser("renew", help="renew an existing cooperative device lock", parents=[device])
    lck_ren.add_argument("--ttl", type=float, default=1800.0, help="new TTL in seconds (default 1800)")
    lck_ren.add_argument("--workload", help="optional updated workload label")
    lck_ren.add_argument("--device-key", help="explicit lock key (skip device resolution)")
    lck_ren.add_argument("--pool-config", help="override pool config path for fastboot/SSH alias lookup")

    lck_rel = lck_sub.add_parser("release", help="release a cooperative device lock", parents=[device])
    lck_rel.add_argument("--force", action="store_true", help="release even if owned by another owner")
    lck_rel.add_argument("--device-key", help="explicit lock key (skip device resolution)")
    lck_rel.add_argument("--pool-config", help="override pool config path for fastboot/SSH alias lookup")

    lck_rec = lck_sub.add_parser(
        "reconcile",
        help="reconcile stale holder / dirty-device state and clear quarantine",
        parents=[device],
    )
    lck_rec.add_argument("--reason", required=True, help="reconciliation verification note")
    lck_rec.add_argument("--device-key", help="explicit lock key (skip device resolution)")
    lck_rec.add_argument("--pool-config", help="override pool config path for fastboot/SSH alias lookup")

    sub.add_parser("inventory", help="print every display as JSON", parents=[device])

    tree = sub.add_parser("tree", help="dump element tree with refs as JSON", parents=[device])
    tree.add_argument("logical_id", type=int, help="logical display id")
    tree.add_argument("--treedump-jar", help="path to treedump.jar (or set PHONELAB_TREEDUMP_JAR)")
    tree.add_argument("--app", action="append", default=[], help="additional package name for text/act")
    _add_fallback_flags(tree)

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

    tp = sub.add_parser("tap", help="tap a mark ('#N'), ref, or --xy/--pct coordinates with `input -d`", parents=[device])
    tp.add_argument("logical_id", nargs="?", type=int, help="logical display id (optional with --xy/--pct)")
    tp.add_argument("target", nargs="?", help="'#N' (mark number) or a ref")
    tp.add_argument("--xy", help="pixel coordinates X,Y (bypasses accessibility tree)")
    tp.add_argument("--pct", help="normalized coordinates FX,FY in [0.0, 1.0] (bypasses accessibility tree)")
    tp.add_argument("--display", help="display selector for --xy/--pct ('active', 'cover', 'inner', 'agent', or logical id)")
    tp.add_argument("--expect-ref", help="refuse unless the target resolves to this ref (stale-overlay guard)")
    tp.add_argument("--include-system", action="store_true",
                    help="number system windows too (must match the `marks` call)")
    tp.add_argument("--treedump-jar", help="path to treedump.jar (or set PHONELAB_TREEDUMP_JAR)")
    tp.add_argument("--app", action="append", default=[],
                    help="additional package that may be tapped (default: the two Cua apps only)")
    _add_fallback_flags(tp)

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
    if show_pool:
        lock_dir = getattr(args, "lock_dir", None)
        for rec, item in zip(records, public_list):
            st = lock_status(rec.lock_key or rec.codename or rec.tag, lock_dir=lock_dir)
            item["locked"] = st["locked"]
            item["quarantined"] = st["quarantined"]
            item["lock_owner"] = st["lock"].get("owner") if st["locked"] and st["lock"] else None
            item["workload"] = st["lock"].get("workload") if st["locked"] and st["lock"] else None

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
                if item.get("quarantined"):
                    lock_s = " [quarantined]"
                elif item.get("locked"):
                    lock_s = f" [locked:{item.get('lock_owner') or '?'}]"
                else:
                    lock_s = " [free]"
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


def _handle_lock(args: argparse.Namespace) -> int:
    adb: Adb | None = None
    pool_config = getattr(args, "pool_config", None)
    try:
        if getattr(args, "device_key", None):
            key = device_lock_key(args.device_key)
        else:
            try:
                adb = _resolve_adb(args)
                key = device_lock_key(adb)
            except AdbError:
                if not args.device:
                    raise
                pool_key = resolve_pool_lock_key(args.device, pool_config=pool_config)
                if not pool_key:
                    raise
                key = device_lock_key(pool_key)
    except AdbError as exc:
        return _emit_error(args, str(exc), code=2, adb=adb)

    owner = args.lock_owner
    lock_dir = getattr(args, "lock_dir", None)
    try:
        if args.lock_command == "status":
            res = lock_status(key, lock_dir=lock_dir)
            try:
                host_tag = load_pool_config(pool_config).host
            except AdbError:
                host_tag = ""
            if host_tag:
                res["host"] = host_tag
            if args.json:
                _emit_json({"ok": True, **res}, adb)
            else:
                state = "quarantined" if res["quarantined"] else ("locked" if res["locked"] else "unlocked")
                detail = (
                    f" reason={res.get('quarantine_reason')}"
                    if res["quarantined"] and res.get("quarantine_reason")
                    else (f" owner={res['lock'].get('owner')}" if res["locked"] and res["lock"] else "")
                )
                print(f"{res['device']}: {state}{detail}")
            return 0
        if args.lock_command == "acquire":
            eff_owner = owner or f"phonelab-{os.getpid()}"
            lock_info = acquire_lock(
                key,
                owner=eff_owner,
                ttl_s=args.ttl,
                lock_dir=lock_dir,
                command="lock acquire",
                force=args.force,
                pid=args.pid,
                default_pid=os.getppid(),
                process_start_token=getattr(args, "process_start_token", None),
                workload=getattr(args, "workload", None),
            )
            if args.json:
                _emit_json({"ok": True, "lock": lock_info}, adb)
            else:
                print(f"{lock_info['device']}: acquired by {lock_info['owner']} until {lock_info['expires_at']}")
            return 0
        if args.lock_command == "renew":
            lock_info = renew_lock(
                key,
                owner=owner,
                ttl_s=args.ttl,
                lock_dir=lock_dir,
                workload=getattr(args, "workload", None),
            )
            if args.json:
                _emit_json({"ok": True, "lock": lock_info}, adb)
            else:
                print(f"{lock_info['device']}: renewed for {lock_info['owner']} until {lock_info['expires_at']}")
            return 0
        if args.lock_command == "release":
            res = release_lock(key, owner=owner, lock_dir=lock_dir, force=args.force)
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
            )
            if args.json:
                _emit_json({"ok": True, **res}, adb)
            else:
                print(f"{res['device']}: reconciled by {res['owner']} ({res['reason']})")
            return 0
    except LockError as exc:
        return _emit_error(args, str(exc), code=4, adb=adb, reason=exc.reason)
    return 2


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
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

    if args.command == "inventory":
        displays = [to_json(d) for d in inventory(adb)]
        if args.json:
            _emit_json({"ok": True, "device": adb.tag, "displays": displays}, adb)
        else:
            print(adb.redact(json.dumps(displays, indent=2)))
        return 0
    if args.command == "capture":
        return handle_capture_cli(args, adb, device_dir)
    if args.command == "record":
        return handle_record_cli(args, adb, device_dir)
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
        except LockError as exc:
            return _emit_error(args, str(exc), code=4, adb=adb, reason=exc.reason)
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
        except LockError as exc:
            return _emit_error(args, str(exc), code=4, adb=adb, reason=exc.reason)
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
        except LockError as exc:
            return _emit_error(args, str(exc), code=4, adb=adb, reason=exc.reason)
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
        except LockError as exc:
            return _emit_error(args, str(exc), code=4, adb=adb, reason=exc.reason)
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
        except LockError as exc:
            return _emit_error(args, str(exc), code=4, adb=adb, reason=exc.reason)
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
