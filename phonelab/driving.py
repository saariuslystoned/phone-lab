"""Zero-a11y device driving: coordinate resolution, input -d actions, am start diagnostics, blocking modals."""
from __future__ import annotations

import argparse
import json
import math
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any, Callable, Sequence

from .adb import Adb, AdbError
from .displays import Display, inventory, resolve_display
from .refs import assign_refs, tap_point
from .trails import PACKAGE_RE
from .uiautomator import UiautomatorError, dump_uiautomator_tree

DRIVING_COMMANDS = ("double-tap", "drag", "swipe", "key", "launch", "force-stop", "dismiss-modals")

_COORD_PAIR_RE = re.compile(r"^\s*(-?\d+)\s*[,xX]\s*(-?\d+)\s*$")
_PCT_PAIR_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*,\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*$")


class DriveError(Exception):
    """Device driving error. Messages never include unredacted serials."""


def parse_xy(value: str | Sequence[int]) -> tuple[int, int]:
    """Parse `'X,Y'` (or `(x, y)`) into integer pixel coordinates `(x, y)`."""
    if isinstance(value, (tuple, list)):
        if len(value) != 2 or any(isinstance(v, bool) or not isinstance(v, int) for v in value):
            raise DriveError(f"invalid xy coordinates: {value!r}")
        x, y = int(value[0]), int(value[1])
    elif isinstance(value, str):
        m = _COORD_PAIR_RE.fullmatch(value)
        if not m:
            raise DriveError(f"invalid xy coordinates {value!r}; expected X,Y integers")
        x, y = int(m.group(1)), int(m.group(2))
    else:
        raise DriveError(f"invalid xy coordinates: {value!r}")
    if x < 0 or y < 0:
        raise DriveError(f"xy coordinates must be non-negative, got ({x}, {y})")
    return x, y


def parse_pct(value: str | Sequence[float]) -> tuple[float, float]:
    """Parse `'FX,FY'` (or `(fx, fy)`) into normalized coordinates in `[0.0, 1.0]`."""
    if isinstance(value, (tuple, list)):
        if len(value) != 2 or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in value):
            raise DriveError(f"invalid pct coordinates: {value!r}")
        fx, fy = float(value[0]), float(value[1])
    elif isinstance(value, str):
        m = _PCT_PAIR_RE.fullmatch(value)
        if not m:
            raise DriveError(f"invalid pct coordinates {value!r}; expected FX,FY in [0.0, 1.0]")
        fx, fy = float(m.group(1)), float(m.group(2))
    else:
        raise DriveError(f"invalid pct coordinates: {value!r}")
    if not (math.isfinite(fx) and math.isfinite(fy)):
        raise DriveError(f"pct coordinates must be finite, got ({fx}, {fy})")
    if not (0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0):
        raise DriveError(f"pct coordinates must be within [0.0, 1.0], got ({fx}, {fy})")
    return fx, fy


def _redact(adb: Any, text: str) -> str:
    fn = getattr(adb, "redact", None)
    if callable(fn):
        return fn(text)
    inner = getattr(adb, "adb", None)
    fn = getattr(inner, "redact", None)
    if callable(fn):
        return fn(text)
    return text


def _resolve_target_display(
    display: Display | Sequence[Display] | Adb,
    selector: str | int | None = None,
) -> Display:
    if isinstance(display, Display):
        target = display
    else:
        if hasattr(display, "shell") and not isinstance(display, (list, tuple)):
            displays = inventory(display)  # type: ignore[arg-type]
        else:
            displays = list(display)  # type: ignore[arg-type]
        try:
            target = resolve_display(displays, selector)
        except Exception as exc:
            raise DriveError(str(exc)) from None

    if target.state == "OFF":
        raise DriveError(f"display {target.logical_id} ({target.name}) is OFF")
    if target.logical_id is None:
        raise DriveError(f"display {target.name!r} has no logical_id")
    if not target.width or not target.height or target.width <= 0 or target.height <= 0:
        raise DriveError(f"display {target.logical_id} has unknown dimensions ({target.width}x{target.height})")
    return target


def resolve_coordinates(
    display: Display | Sequence[Display] | Adb,
    *,
    xy: str | Sequence[int] | None = None,
    pct: str | Sequence[float] | None = None,
    selector: str | int | None = None,
) -> tuple[int, int]:
    """Resolve `xy` or `pct` onto `display` with foldable posture awareness and `[0, w) x [0, h)` bounds check."""
    if (xy is None) == (pct is None):
        raise DriveError("provide exactly one of xy or pct")

    target = _resolve_target_display(display, selector=selector)
    width = int(target.width)  # checked > 0 above
    height = int(target.height)

    if xy is not None:
        x, y = parse_xy(xy)
    else:
        assert pct is not None
        fx, fy = parse_pct(pct)
        x = min(width - 1, max(0, int(round(fx * width)))) if fx == 1.0 else int(round(fx * width))
        y = min(height - 1, max(0, int(round(fy * height)))) if fy == 1.0 else int(round(fy * height))
        # Clamp 0.9999 rounding edge to width-1/height-1 while strictly enforcing [0.0, 1.0].
        if x == width:
            x = width - 1
        if y == height:
            y = height - 1

    if not (0 <= x < width and 0 <= y < height):
        raise DriveError(
            f"coordinates ({x}, {y}) out of bounds for display {target.logical_id} ({width}x{height})"
        )
    return x, y


def _validate_logical_id(logical_id: int) -> int:
    if isinstance(logical_id, bool) or not isinstance(logical_id, int) or logical_id < 0:
        raise DriveError(f"invalid logical_id: {logical_id!r}")
    return logical_id


def _run_input(adb: Any, *args: str, timeout: float = 15.0) -> str:
    try:
        return adb.shell("input", *args, timeout=timeout)
    except AdbError as exc:
        raise DriveError(_redact(adb, str(exc))) from None


def tap_xy(adb: Any, x: int, y: int, *, logical_id: int = 0) -> dict[str, Any]:
    """Tap pixel `(x, y)` on `logical_id` via `input -d <logical_id> tap x y`."""
    lid = _validate_logical_id(logical_id)
    ix, iy = parse_xy((int(x), int(y)))
    _run_input(adb, "-d", str(lid), "tap", str(ix), str(iy))
    return {"ok": True, "action": "tap", "display_id": lid, "x": ix, "y": iy}


def double_tap_xy(
    adb: Adb, x: int, y: int, *, interval_ms: int = 80, logical_id: int = 0,
) -> dict[str, Any]:
    """Keep both taps and the delay in one device shell to avoid a host round trip."""
    lid = _validate_logical_id(logical_id)
    x, y = parse_xy((x, y))
    if not 0 <= interval_ms <= 60_000:
        raise DriveError("interval_ms must be between 0 and 60000")
    tap = ("-d", str(lid), "tap", str(x), str(y))
    _run_input(adb, *tap, "&&", "sleep", f"{interval_ms / 1000:.3f}", "&&", "input", *tap,
               timeout=15 + interval_ms / 1000)
    return {"ok": True, "action": "double-tap", "display_id": lid, "x": x, "y": y, "interval_ms": interval_ms}


def swipe_xy(
    adb: Any,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    duration_ms: int = 300,
    logical_id: int = 0,
) -> dict[str, Any]:
    """Swipe from `(x1, y1)` to `(x2, y2)` on `logical_id` via `input -d <logical_id> swipe`."""
    lid = _validate_logical_id(logical_id)
    ix1, iy1 = parse_xy((int(x1), int(y1)))
    ix2, iy2 = parse_xy((int(x2), int(y2)))
    dur = int(duration_ms)
    if dur <= 0:
        raise DriveError(f"duration_ms must be positive, got {dur}")
    _run_input(adb, "-d", str(lid), "swipe", str(ix1), str(iy1), str(ix2), str(iy2), str(dur))
    return {"ok": True, "action": "swipe", "display_id": lid, "from": [ix1, iy1], "to": [ix2, iy2], "duration_ms": dur}


def drag_xy(
    adb: Any,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    duration_ms: int = 500,
    logical_id: int = 0,
    drag_and_drop: bool = False,
) -> dict[str, Any]:
    """Drag from `(x1, y1)` to `(x2, y2)` on `logical_id` via `input -d <logical_id> swipe|draganddrop`."""
    lid = _validate_logical_id(logical_id)
    ix1, iy1 = parse_xy((int(x1), int(y1)))
    ix2, iy2 = parse_xy((int(x2), int(y2)))
    dur = int(duration_ms)
    if dur <= 0:
        raise DriveError(f"duration_ms must be positive, got {dur}")
    subcmd = "draganddrop" if drag_and_drop else "swipe"
    _run_input(adb, "-d", str(lid), subcmd, str(ix1), str(iy1), str(ix2), str(iy2), str(dur))
    return {
        "ok": True,
        "action": "drag",
        "subcommand": subcmd,
        "display_id": lid,
        "from": [ix1, iy1],
        "to": [ix2, iy2],
        "duration_ms": dur,
    }


def send_key(
    adb: Any, keycode: str | int, *, logical_id: int = 0, hold_ms: int | None = None,
) -> dict[str, Any]:
    """Send a keyevent, optionally held by Android for a specific duration."""
    lid = _validate_logical_id(logical_id)
    code = str(keycode).strip()
    if not re.fullmatch(r"[A-Za-z0-9_]+", code):
        raise DriveError(f"invalid keycode: {keycode!r}")
    result = {"ok": True, "action": "key", "display_id": lid, "keycode": code}
    if hold_ms is None:
        _run_input(adb, "-d", str(lid), "keyevent", code)
    else:
        if not 1 <= hold_ms <= 60_000:
            raise DriveError("hold_ms must be between 1 and 60000")
        # Older input implementations may interpret an unknown option as another key.
        if not re.search(r"(?m)^\s*keyevent\b[^\n]*--duration\b", _run_input(adb, "help")):
            raise DriveError("this device does not advertise input keyevent --duration")
        _run_input(adb, "-d", str(lid), "keyevent", "--duration", str(hold_ms), code,
                   timeout=15 + hold_ms / 1000)
        result["hold_ms"] = hold_ms
    return result


def force_stop(adb: Adb, package: str) -> dict[str, Any]:
    """Verify both the package process and its private :service processes are gone."""
    if not PACKAGE_RE.fullmatch(package):
        raise DriveError(f"invalid package name: {package!r}")
    if adb.shell("am", "force-stop", package).strip():
        raise DriveError(f"unexpected am force-stop output for {package}")
    # pidof exits nonzero on no match, which would be ambiguous with an ADB failure.
    lines = adb.shell("ps", "-A", "-o", "PID,NAME").strip().splitlines()
    if len(lines) < 2 or lines[0].split() != ["PID", "NAME"]:
        raise DriveError("cannot verify force-stop: missing process list")
    pids = []
    for line in lines[1:]:
        fields = line.split(None, 1)
        if len(fields) != 2 or not fields[0].isdigit():
            raise DriveError("cannot verify force-stop: malformed process list")
        if fields[1].partition(":")[0] == package:
            pids.append(int(fields[0]))
    if pids:
        raise DriveError(f"{package} still running after force-stop: PIDs {pids}")
    return {"ok": True, "action": "force-stop", "package": package, "pids": pids}


def parse_am_start_error(output: str | None, package: str, activity: str | None = None) -> str | None:
    """Return an actionable diagnostic message if `am start` output indicates failure, else `None`."""
    if not output:
        return None
    text = output.strip()
    if not text:
        return None
    target = f"{package}/{activity}" if activity else package
    low = text.lower()

    if "securityexception" in low or "permission denial" in low or "not exported" in low:
        return (
            f"am start failed (SecurityException) for {target}: activity is not exported "
            f"(android:exported=\"false\") or requires a signature/runtime permission that shell lacks; "
            f"launch the exported launcher activity or mark android:exported=\"true\" in debug builds. "
            f"Raw: {text.splitlines()[0][:200]}"
        )
    if "activitynotfoundexception" in low or "unable to find explicit activity" in low:
        return (
            f"am start failed (ActivityNotFoundException) for {target}: component not declared in "
            f"AndroidManifest.xml or disabled; verify component with `pm resolve-activity --brief {package}`."
        )
    if "error type 3" in low or "does not exist" in low:
        return (
            f"am start failed (Error type 3) for {target}: activity class or package does not exist "
            f"(check installation with `pm path {package}` and fully-qualified component name)."
        )

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    errors = [ln for ln in lines if ln.startswith("Error")]
    if errors:
        return f"am start failed for {target}: {errors[-1]}"
    statuses = [ln for ln in lines if ln.startswith("Status:")]
    if statuses:
        status_val = statuses[-1].split(":", 1)[1].strip()
        if status_val != "ok":
            return f"am start failed for {target}: Status: {status_val}"
    if "unable to resolve intent" in low or "exception occurred" in low:
        return f"am start failed for {target}: {lines[-1][:200]}"
    return None


_LAUNCHER_INTENT = ("-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER")


def _resolve_launcher(adb: Adb, package: str) -> str | None:
    """Resolve the exported launcher or alias, whose class namespace may differ from the app ID."""
    try:
        out = adb.shell("cmd", "package", "resolve-activity", "--brief", "--user", "current",
                        *_LAUNCHER_INTENT, "-p", package)
    except AdbError:
        return None  # Older package managers may not support this query.
    for line in reversed(out.splitlines()):
        pkg, _, activity = line.strip().partition("/")
        if pkg == package and re.fullmatch(r"\.?[\w$]+(?:\.[\w$]+)*", activity):
            return activity
    return None


def launch_activity(
    adb: Adb,
    package: str,
    activity: str | None = None,
    *,
    logical_id: int = 0,
    fresh: bool = False,
    extras: dict[str, Any] | None = None,
    wait: bool = True,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Launch `package` (or `package/activity`) on `logical_id` via `am start`, raising `DriveError` on failure."""
    if not isinstance(package, str) or not PACKAGE_RE.fullmatch(package):
        raise DriveError(f"invalid package name: {package!r}")
    lid = _validate_logical_id(logical_id)
    if extras and not activity:
        raise DriveError("extras require an explicit activity")

    try:
        if fresh:
            adb.shell("am", "force-stop", package, timeout=15.0)

        am_cmd = ["am", "start"]
        if wait:
            am_cmd.append("-W")
        am_cmd.extend(["--display", str(lid)])
        if not activity:
            am_cmd.extend(_LAUNCHER_INTENT)
            activity = _resolve_launcher(adb, package)
        if activity:
            am_cmd.extend(["-n", f"{package}/{activity}"])
        else:
            # Keep display targeting and -W even when resolution is unavailable.
            am_cmd.extend(["-p", package])

        if extras:
            for k, v in extras.items():
                if isinstance(v, bool):
                    am_cmd.extend(["--ez", k, "true" if v else "false"])
                elif isinstance(v, int):
                    am_cmd.extend(["--ei", k, str(v)])
                elif isinstance(v, str):
                    am_cmd.extend(["--es", k, v])
                else:
                    raise DriveError(f"extra {k!r} must be bool, int, or str")

        out = adb.shell(*[shlex.quote(a) for a in am_cmd], timeout=timeout)
    except AdbError as exc:
        err_msg = parse_am_start_error(str(exc), package, activity) or f"launch failed for {package}: {exc}"
        raise DriveError(_redact(adb, err_msg)) from None

    err = parse_am_start_error(out, package, activity)
    if err:
        raise DriveError(adb.redact(err))

    return {
        "ok": True,
        "action": "launch",
        "package": package,
        "activity": activity,
        "display_id": lid,
        "fresh": fresh,
        "output": adb.redact(out.strip()),
    }


def _node_label(node: dict[str, Any]) -> str:
    return str(node.get("text") or node.get("desc") or "").strip()


def _is_button_node(node: dict[str, Any]) -> bool:
    if not node.get("visible", True) or not node.get("enabled", True):
        return False
    cls = str(node.get("class") or "")
    rid = str(node.get("id") or "")
    return bool(node.get("clickable") or "Button" in cls or rid.startswith("android:id/button") or rid.startswith("android:id/aerr_"))


def _pick_dismiss_button(
    nodes: list[dict[str, Any]],
    *,
    win_id: int | None,
    preferred_ids: tuple[str, ...],
    preferred_labels: tuple[str, ...],
) -> dict[str, Any] | None:
    pool = [n for n in nodes if _is_button_node(n)]
    if win_id is not None:
        in_win = [n for n in pool if n.get("w") == win_id]
        if in_win:
            pool = in_win

    for pid in preferred_ids:
        for n in pool:
            if n.get("id") == pid:
                return n
    for label in preferred_labels:
        for n in pool:
            if _node_label(n).lower() == label:
                return n
    for label in preferred_labels:
        for n in pool:
            if label in _node_label(n).lower():
                return n
    return None


def detect_blocking_modal(tree_reply: dict[str, Any], *, anr_action: str = "close") -> dict[str, Any] | None:
    """Detect Android blocking system modals (16 KiB ELF page-size, legacy target-SDK, ANR wait/close)."""
    if not isinstance(tree_reply, dict) or not tree_reply.get("ok"):
        return None
    nodes = tree_reply.get("nodes") or []
    if not nodes:
        return None

    # 1. ANR / crash dialog
    for node in nodes:
        nid = str(node.get("id") or "")
        lbl = _node_label(node)
        low = lbl.lower()
        if (
            nid in ("android:id/aerr_wait", "android:id/aerr_close", "android:id/aerr_restart")
            or "isn't responding" in low
            or "not responding" in low
            or "keeps stopping" in low
            or "has stopped" in low
        ):
            if anr_action == "wait":
                pref_ids = ("android:id/aerr_wait", "android:id/aerr_close", "android:id/button1")
                pref_labels = ("wait", "close app", "close", "ok")
            else:
                pref_ids = ("android:id/aerr_close", "android:id/aerr_restart", "android:id/closeButton", "android:id/button1")
                pref_labels = ("close app", "close", "ok", "wait")
            btn = _pick_dismiss_button(nodes, win_id=node.get("w"), preferred_ids=pref_ids, preferred_labels=pref_labels)
            return {
                "kind": "anr",
                "message": lbl or nid,
                "package": node.get("package"),
                "button_label": _node_label(btn) if btn else None,
                "tap": list(tap_point(btn)) if btn else None,
            }

    # 2. 16 KiB ELF page-size compatibility dialog
    for node in nodes:
        lbl = _node_label(node)
        low = lbl.lower()
        has_16k = ("16 kb" in low) or ("16kib" in low) or ("16 kib" in low) or ("16-kb" in low) or ("page size" in low)
        has_compat = ("compat" in low) or ("alignment" in low) or ("elf" in low) or ("page size" in low) or ("mode" in low) or ("properly" in low)
        if has_16k and has_compat:
            btn = _pick_dismiss_button(
                nodes,
                win_id=node.get("w"),
                preferred_ids=("android:id/button1",),
                preferred_labels=("ok", "got it", "understood", "continue", "dismiss", "close"),
            )
            return {
                "kind": "elf_16k",
                "message": lbl,
                "package": node.get("package"),
                "button_label": _node_label(btn) if btn else None,
                "tap": list(tap_point(btn)) if btn else None,
            }

    # 3. Legacy target-SDK warning dialog
    for node in nodes:
        lbl = _node_label(node)
        low = lbl.lower()
        if (
            "older version of android" in low
            or "built for an older version" in low
            or ("target sdk" in low and "legacy" in low)
        ):
            btn = _pick_dismiss_button(
                nodes,
                win_id=node.get("w"),
                preferred_ids=("android:id/button1",),
                preferred_labels=("ok", "continue", "got it", "dismiss", "close"),
            )
            return {
                "kind": "legacy_target_sdk",
                "message": lbl,
                "package": node.get("package"),
                "button_label": _node_label(btn) if btn else None,
                "tap": list(tap_point(btn)) if btn else None,
            }

    return None


def dismiss_blocking_modals(
    adb: Adb,
    *,
    logical_id: int = 0,
    max_attempts: int = 3,
    anr_action: str = "close",
    tree_fn: Callable[[int], dict[str, Any]] | None = None,
    treedump_jar: Path | None = None,
) -> dict[str, Any]:
    """Detect and dismiss blocking Android modals (16 KiB ELF, legacy target-SDK, ANR)."""
    lid = _validate_logical_id(logical_id)
    dismissed: list[dict[str, Any]] = []

    def _read_tree() -> dict[str, Any]:
        if tree_fn is not None:
            reply = tree_fn(lid)
            if reply.get("ok") and "refs" not in reply:
                assign_refs(reply)
            return reply
        if treedump_jar is not None and Path(treedump_jar).is_file():
            from .tree import TreeDumper, TreeError
            dumper = TreeDumper(adb, Path(treedump_jar))
            try:
                dumper.start()
                reply = dumper.tree(lid)
                if reply.get("ok"):
                    assign_refs(reply)
                    return reply
            except TreeError:
                pass
            finally:
                dumper.stop()
        return dump_uiautomator_tree(adb, logical_id=lid)

    if max_attempts < 1:
        raise DriveError("max_attempts must be positive")
    for attempt in range(max_attempts):
        try:
            tree_reply = _read_tree()
        except UiautomatorError as exc:
            tree_reply = {"ok": False, "error": str(exc)}
        if not tree_reply.get("ok"):
            # A failed dump is not evidence that the screen is clear. Never send blind input.
            if attempt + 1 < max_attempts:
                time.sleep(0.2)
                continue
            return {
                "ok": False, "display_id": lid, "count": len(dismissed), "dismissed": dismissed,
                "error": adb.redact(str(tree_reply.get("error") or "unable to read UI tree")),
            }
        modal = detect_blocking_modal(tree_reply, anr_action=anr_action)
        if modal is None:
            break
        tap_coords = modal.get("tap")
        if tap_coords:
            tap_xy(adb, tap_coords[0], tap_coords[1], logical_id=lid)
            method = "tap"
        else:
            send_key(adb, "KEYCODE_ENTER", logical_id=lid)
            method = "key"
        dismissed.append({
            "kind": modal["kind"],
            "message": adb.redact(str(modal.get("message") or "")),
            "button_label": modal.get("button_label"),
            "tap": tap_coords,
            "method": method,
        })

    return {
        "ok": True,
        "display_id": lid,
        "count": len(dismissed),
        "dismissed": dismissed,
    }


def _parse_two_points_from_args(args: argparse.Namespace, display: Display) -> tuple[tuple[int, int], tuple[int, int]]:
    coords = getattr(args, "coords", None) or []
    if coords:
        if len(coords) != 4:
            raise DriveError("positional coordinates require exactly 4 integers: x1 y1 x2 y2")
        p1 = resolve_coordinates(display, xy=(int(coords[0]), int(coords[1])))
        p2 = resolve_coordinates(display, xy=(int(coords[2]), int(coords[3])))
        return p1, p2
    if args.from_pct and args.to_pct:
        return resolve_coordinates(display, pct=args.from_pct), resolve_coordinates(display, pct=args.to_pct)
    if args.from_xy and args.to_xy:
        return resolve_coordinates(display, xy=args.from_xy), resolve_coordinates(display, xy=args.to_xy)
    raise DriveError("provide either `x1 y1 x2 y2`, `--from X1,Y1 --to X2,Y2`, or `--from-pct FX1,FY1 --to-pct FX2,FY2`")


def _parse_extras(args: argparse.Namespace) -> dict[str, Any] | None:
    extras: dict[str, Any] = {}
    for k, v in getattr(args, "ez", None) or []:
        low = v.lower()
        if low == "true":
            extras[k] = True
        elif low == "false":
            extras[k] = False
        else:
            raise DriveError(f"invalid boolean for --ez {k}: {v!r}")
    for k, v in getattr(args, "ei", None) or []:
        try:
            extras[k] = int(v)
        except ValueError:
            raise DriveError(f"invalid integer for --ei {k}: {v!r}") from None
    for k, v in getattr(args, "es", None) or []:
        extras[k] = v
    return extras or None


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    if "--json" not in parser._option_string_actions:
        parser.add_argument("--json", action="store_true", help="emit JSON output")


def register_driving_cli(subparsers: Any, device_parent: argparse.ArgumentParser) -> None:
    """Register input and app control commands."""
    tp = subparsers.add_parser("double-tap", help="tap twice at the same pixel", parents=[device_parent])
    tp.add_argument("x", type=int)
    tp.add_argument("y", type=int)
    tp.add_argument("--interval-ms", type=int, default=80, help="delay between taps in ms (default 80)")
    tp.add_argument("--display", help="display selector or logical id")
    _add_json_flag(tp)

    fp = subparsers.add_parser("force-stop", help="stop an app and verify process exit", parents=[device_parent])
    fp.add_argument("package", help="Android package name")
    _add_json_flag(fp)

    for cmd_name, help_text, default_dur in (
        ("drag", "drag from (x1,y1) to (x2,y2) via `input -d`", 500),
        ("swipe", "swipe from (x1,y1) to (x2,y2) via `input -d`", 300),
    ):
        p = subparsers.add_parser(cmd_name, help=help_text, parents=[device_parent])
        p.add_argument("coords", nargs="*", type=int, help="optional x1 y1 x2 y2 pixel coordinates")
        p.add_argument("--display", help="display selector: 'active', 'cover', 'inner', 'agent', or logical id")
        p.add_argument("--from", dest="from_xy", help="start pixel coordinates X1,Y1")
        p.add_argument("--to", dest="to_xy", help="end pixel coordinates X2,Y2")
        p.add_argument("--from-pct", help="start normalized coordinates FX1,FY1 in [0, 1]")
        p.add_argument("--to-pct", help="end normalized coordinates FX2,FY2 in [0, 1]")
        p.add_argument("--duration", type=int, default=default_dur, help=f"gesture duration in ms (default {default_dur})")
        if cmd_name == "drag":
            p.add_argument("--drag-and-drop", action="store_true", help="use `input draganddrop` instead of `input swipe`")
        _add_json_flag(p)

    kp = subparsers.add_parser("key", help="send keyevent via `input -d`", parents=[device_parent])
    kp.add_argument("keycode", help="Android keycode (e.g. KEYCODE_BACK, KEYCODE_HOME, 4)")
    kp.add_argument("--display", help="display selector: 'active', 'cover', 'inner', 'agent', or logical id")
    kp.add_argument("--hold-ms", type=int, help="hold for 1–60000 ms (requires input keyevent --duration)")
    _add_json_flag(kp)

    lp = subparsers.add_parser("launch", help="launch an app or activity with `am start` diagnostics", parents=[device_parent])
    lp.add_argument("package", help="Android package name")
    lp.add_argument("--activity", help="explicit activity component name")
    lp.add_argument("--display", help="display selector: 'active', 'cover', 'inner', 'agent', or logical id")
    lp.add_argument("--fresh", action="store_true", help="force-stop package before launching")
    lp.add_argument("--ez", nargs=2, action="append", metavar=("KEY", "BOOL"), help="boolean intent extra")
    lp.add_argument("--ei", nargs=2, action="append", metavar=("KEY", "INT"), help="integer intent extra")
    lp.add_argument("--es", nargs=2, action="append", metavar=("KEY", "STR"), help="string intent extra")
    _add_json_flag(lp)

    dp = subparsers.add_parser("dismiss-modals", help="detect and dismiss blocking system dialogs", parents=[device_parent])
    dp.add_argument("--display", help="display selector: 'active', 'cover', 'inner', 'agent', or logical id")
    dp.add_argument("--max-attempts", type=int, default=3, help="maximum modal dismissal attempts (default 3)")
    dp.add_argument("--anr-action", choices=("close", "wait"), default="close", help="how to dismiss ANR dialogs")
    dp.add_argument("--treedump-jar", help="optional path to treedump.jar")
    _add_json_flag(dp)


def handle_driving_cli(args: argparse.Namespace, adb: Adb, device_dir: Path | None = None) -> int | None:
    """Handle input and app control commands, returning None if unhandled."""
    cmd = getattr(args, "command", None)
    if cmd not in DRIVING_COMMANDS:
        return None

    try:
        if cmd == "force-stop":
            res = force_stop(adb, args.package)
            print(adb.redact(json.dumps(res, indent=2)))
            return 0
        target_display = _resolve_target_display(adb, selector=getattr(args, "display", None))
        lid = int(target_display.logical_id)  # type: ignore[arg-type]

        if cmd == "double-tap":
            x, y = resolve_coordinates(target_display, xy=(args.x, args.y))
            res = double_tap_xy(adb, x, y, interval_ms=args.interval_ms, logical_id=lid)
        elif cmd == "drag":
            p1, p2 = _parse_two_points_from_args(args, target_display)
            res = drag_xy(
                adb, p1[0], p1[1], p2[0], p2[1],
                duration_ms=args.duration, logical_id=lid,
                drag_and_drop=bool(getattr(args, "drag_and_drop", False)),
            )
        elif cmd == "swipe":
            p1, p2 = _parse_two_points_from_args(args, target_display)
            res = swipe_xy(adb, p1[0], p1[1], p2[0], p2[1], duration_ms=args.duration, logical_id=lid)
        elif cmd == "key":
            res = send_key(adb, args.keycode, logical_id=lid, hold_ms=args.hold_ms)
        elif cmd == "launch":
            extras = _parse_extras(args)
            res = launch_activity(
                adb, args.package, args.activity,
                logical_id=lid, fresh=bool(args.fresh), extras=extras,
            )
        else:  # dismiss-modals
            jar = Path(args.treedump_jar) if getattr(args, "treedump_jar", None) else None
            res = dismiss_blocking_modals(
                adb, logical_id=lid, max_attempts=args.max_attempts,
                anr_action=args.anr_action, treedump_jar=jar,
            )
        print(adb.redact(json.dumps(res, indent=2)))
        return 0 if res["ok"] else 1
    except (DriveError, AdbError, ValueError) as exc:
        err_msg = adb.redact(str(exc))
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": err_msg}, indent=2))
        else:
            print(f"error: {err_msg}", file=sys.stderr)
        return 1
