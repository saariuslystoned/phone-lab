"""Trail model: schemas, load/save/validate, script parsing, sha256 (no device)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TRAIL_SCHEMA = "phone-lab.trail.v1"
ACTION_KINDS = ("launch", "tap", "set_text", "key", "swipe", "drag", "wait_for", "sleep", "resize")
PREDICATE_KINDS = ("fixture_counter", "text_present", "ref_present", "ref_absent")
PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,59}$")
DEFAULT_TIMEOUT_MS = 5000


class TrailError(Exception):
    """Trail validation, parsing, or loading error. Message is safe to print."""


@dataclass
class Step:
    name: str
    display: str
    action: dict
    predicate: dict | None

    def to_json(self) -> dict:
        return {
            "name": self.name,
            "display": self.display,
            "action": self.action,
            "predicate": self.predicate,
        }


@dataclass
class Trail:
    name: str
    created_at: str
    recorded_on: dict | None
    session: dict
    steps: list[Step]

    def to_json(self) -> dict:
        return {
            "schema": TRAIL_SCHEMA,
            "name": self.name,
            "created_at": self.created_at,
            "recorded_on": self.recorded_on,
            "session": self.session,
            "steps": [s.to_json() for s in self.steps],
        }

    @staticmethod
    def from_json(data: dict) -> "Trail":
        if not isinstance(data, dict):
            raise TrailError("trail root must be a JSON object")
        schema = data.get("schema")
        if schema != TRAIL_SCHEMA:
            raise TrailError(f"invalid schema {schema!r}, expected {TRAIL_SCHEMA!r}")
        name = data.get("name")
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise TrailError(f"invalid trail name: {name!r}")
        created_at = data.get("created_at")
        if not isinstance(created_at, str):
            raise TrailError(f"invalid created_at: {created_at!r}")
        recorded_on = data.get("recorded_on")
        if recorded_on is not None and not isinstance(recorded_on, dict):
            raise TrailError("recorded_on must be an object or null")
        session = data.get("session")
        if not isinstance(session, dict):
            raise TrailError("session must be an object")
        allow_apps = session.get("allow_apps")
        if not isinstance(allow_apps, list) or not allow_apps:
            raise TrailError("session.allow_apps must be a non-empty list")
        for app in allow_apps:
            if not isinstance(app, str) or not PACKAGE_RE.fullmatch(app):
                raise TrailError(f"package {app!r} not a valid package name")
        label = session.get("label")
        if not isinstance(label, str):
            raise TrailError("session.label must be a string")

        raw_steps = data.get("steps")
        if not isinstance(raw_steps, list):
            raise TrailError("steps must be a list")
        steps = []
        for i, s_data in enumerate(raw_steps):
            if not isinstance(s_data, dict):
                raise TrailError(f"step {i}: step must be an object")
            step_name = s_data.get("name")
            if not isinstance(step_name, str):
                raise TrailError(f"step {i}: name must be a string")
            display = s_data.get("display")
            if display != "agent":
                raise TrailError(f"step {i}: invalid display {display!r}, must be 'agent'")
            try:
                action = validate_action(s_data.get("action"))
            except TrailError as exc:
                raise TrailError(f"step {i}: action invalid: {exc}") from None
            try:
                predicate = validate_predicate(s_data.get("predicate"))
            except TrailError as exc:
                raise TrailError(f"step {i}: predicate invalid: {exc}") from None
            steps.append(Step(name=step_name, display=display, action=action, predicate=predicate))
        return Trail(name=name, created_at=created_at, recorded_on=recorded_on, session=session, steps=steps)


def validate_action(action: dict) -> dict:
    if not isinstance(action, dict):
        raise TrailError("action must be an object")
    kind = action.get("kind")
    if kind not in ACTION_KINDS:
        raise TrailError(f"unknown action kind: {kind!r}")
    res = dict(action)
    if kind == "launch":
        pkg = res.get("package")
        if not isinstance(pkg, str) or not PACKAGE_RE.fullmatch(pkg):
            raise TrailError(f"launch package {pkg!r} not allowed")
        res["fresh"] = bool(res.get("fresh", True))
        activity = res.get("activity")
        if activity is not None:
            if not isinstance(activity, str) or not activity:
                raise TrailError("launch activity must be a non-empty string")
        extras = res.get("extras")
        if extras is not None:
            if not isinstance(extras, dict):
                raise TrailError("launch extras must be an object")
            for k, v in extras.items():
                if not isinstance(k, str) or not k:
                    raise TrailError("extra key must be a non-empty string")
                if isinstance(v, bool):
                    pass
                elif isinstance(v, int):
                    pass
                elif isinstance(v, str):
                    pass
                else:
                    raise TrailError(f"extra {k!r} value must be bool, int, or str, got {type(v).__name__}")
            if extras and not activity:
                raise TrailError("launch with extras requires activity")
    elif kind == "tap":
        ref = res.get("ref")
        label = res.get("label")
        xy = res.get("xy")
        pct = res.get("pct")
        if not ref and not label and xy is None and pct is None:
            raise TrailError("tap requires a non-empty ref, label, xy, or pct")
        if ref is not None and (not isinstance(ref, str) or not ref):
            raise TrailError("tap requires a non-empty ref")
        if label is not None and (not isinstance(label, str) or not label):
            raise TrailError("tap requires a non-empty label")
        if xy is not None and pct is not None:
            raise TrailError("tap cannot specify both xy and pct")
        if xy is not None:
            if (
                not isinstance(xy, list)
                or len(xy) != 2
                or not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in xy)
            ):
                raise TrailError("tap 'xy' must be [x, y] non-negative ints")
        if pct is not None:
            if (
                not isinstance(pct, list)
                or len(pct) != 2
                or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and 0.0 <= float(v) <= 1.0 for v in pct)
            ):
                raise TrailError("tap 'pct' must be [fx, fy] numbers in [0.0, 1.0]")
            res["pct"] = [float(pct[0]), float(pct[1])]
        if "recorded" in res:
            if not isinstance(res["recorded"], dict):
                raise TrailError("tap action 'recorded' must be an object")
    elif kind == "set_text":
        ref = res.get("ref")
        label = res.get("label")
        if not ref and not label:
            raise TrailError("set_text requires a non-empty ref or label")
        if ref is not None and (not isinstance(ref, str) or not ref):
            raise TrailError("set_text requires a non-empty ref")
        if label is not None and (not isinstance(label, str) or not label):
            raise TrailError("set_text requires a non-empty label")
        text = res.get("text")
        if not isinstance(text, str):
            raise TrailError("set_text requires string text")
        res["clear_first"] = bool(res.get("clear_first", True))
        if "recorded" in res:
            if not isinstance(res["recorded"], dict):
                raise TrailError("set_text action 'recorded' must be an object")
    elif kind == "key":
        keycode = res.get("keycode")
        if not isinstance(keycode, str) or not keycode:
            raise TrailError("key requires a non-empty keycode")
    elif kind in ("swipe", "drag"):
        frm = res.get("from")
        to = res.get("to")
        from_pct = res.get("from_pct")
        to_pct = res.get("to_pct")
        has_xy = frm is not None or to is not None
        has_pct = from_pct is not None or to_pct is not None
        if has_xy and has_pct:
            raise TrailError(f"{kind} cannot mix pixel and pct coordinates")
        if has_pct:
            if (
                not isinstance(from_pct, list)
                or len(from_pct) != 2
                or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and 0.0 <= float(v) <= 1.0 for v in from_pct)
            ):
                raise TrailError(f"{kind} requires 'from_pct' as [fx, fy] in [0.0, 1.0]")
            if (
                not isinstance(to_pct, list)
                or len(to_pct) != 2
                or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and 0.0 <= float(v) <= 1.0 for v in to_pct)
            ):
                raise TrailError(f"{kind} requires 'to_pct' as [fx, fy] in [0.0, 1.0]")
            res["from_pct"] = [float(from_pct[0]), float(from_pct[1])]
            res["to_pct"] = [float(to_pct[0]), float(to_pct[1])]
        else:
            if not isinstance(frm, list) or len(frm) != 2 or not all(isinstance(v, int) and not isinstance(v, bool) for v in frm):
                raise TrailError(f"{kind} requires 'from' as [x, y] ints")
            if not isinstance(to, list) or len(to) != 2 or not all(isinstance(v, int) and not isinstance(v, bool) for v in to):
                raise TrailError(f"{kind} requires 'to' as [x, y] ints")
        default_dur = 500 if kind == "drag" else 300
        dur = res.get("duration_ms", default_dur)
        if isinstance(dur, bool) or not isinstance(dur, int) or dur <= 0:
            raise TrailError(f"{kind} duration_ms must be a positive integer")
        res["duration_ms"] = int(dur)
    elif kind == "sleep":
        ms = res.get("ms")
        if not isinstance(ms, int) or isinstance(ms, bool) or ms <= 0:
            raise TrailError("sleep requires ms > 0 integer")
    elif kind == "wait_for":
        pass
    elif kind == "resize":
        size = res.get("size")
        if not isinstance(size, str):
            raise TrailError("resize requires size")
        if size != "reset":
            if not re.fullmatch(r"\d+x\d+", size):
                raise TrailError(f"invalid resize size: {size!r}")
        density = res.get("density")
        if density is not None:
            if not isinstance(density, int) or isinstance(density, bool) or density <= 0:
                raise TrailError("resize density must be a positive integer or null")
        res["density"] = density
    return res


def validate_predicate(pred: dict | None) -> dict | None:
    if pred is None:
        return None
    if not isinstance(pred, dict):
        raise TrailError("predicate must be an object or null")
    kind = pred.get("kind")
    if kind not in PREDICATE_KINDS:
        raise TrailError(f"unknown predicate kind: {kind!r}")
    res = dict(pred)
    if kind == "fixture_counter":
        exp = res.get("expected")
        if not isinstance(exp, int) or isinstance(exp, bool):
            raise TrailError("fixture_counter requires integer expected")
    elif kind == "text_present":
        txt = res.get("text")
        if not isinstance(txt, str) or not txt:
            raise TrailError("text_present requires non-empty text")
    elif kind in ("ref_present", "ref_absent"):
        ref = res.get("ref")
        if not isinstance(ref, str) or not ref:
            raise TrailError(f"{kind} requires non-empty ref")

    timeout_ms = res.get("timeout_ms")
    if timeout_ms is None:
        res["timeout_ms"] = DEFAULT_TIMEOUT_MS
    else:
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms <= 0:
            raise TrailError("timeout_ms must be a positive integer")
    return res


def load_trail(path: Path) -> Trail:
    path = Path(path)
    try:
        data = json.loads(path.read_text())
    except (ValueError, OSError) as exc:
        raise TrailError(f"cannot load trail from {path}: {exc}") from None
    return Trail.from_json(data)


def save_trail(trail: Trail, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(trail.to_json(), indent=2) + "\n")
    os.replace(tmp, path)


def trail_sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def default_label(name: str) -> str:
    return f"phone-lab trail {name}"


def _default_step_name(action: dict, predicate: dict | None) -> str:
    kind = action.get("kind", "")
    if kind == "launch":
        pkg = action.get("package", "")
        return "launch fixture" if pkg == "ai.cua.fixture.notes" else f"launch {pkg}"
    if kind == "tap":
        if action.get("xy") is not None:
            xy = action["xy"]
            return f"tap xy:{xy[0]},{xy[1]}"
        if action.get("pct") is not None:
            pct = action["pct"]
            return f"tap pct:{pct[0]},{pct[1]}"
        if "label" in action and not action.get("ref"):
            return f"tap {action['label']}"
        return f"tap {action.get('ref', '')}"
    if kind == "wait_for":
        if predicate and predicate.get("kind") == "text_present":
            return f"wait for {predicate.get('text')}"
        return "wait_for"
    if kind == "set_text":
        if "label" in action and not action.get("ref"):
            return f"set_text {action['label']}"
        return f"set_text {action.get('ref', '')}"
    if kind == "key":
        return f"key {action.get('keycode', '')}"
    if kind in ("swipe", "drag"):
        return kind
    if kind == "sleep":
        return f"sleep {action.get('ms', '')}ms"
    if kind == "resize":
        return f"resize {action.get('size', '')}"
    return kind


def parse_script_line(line: str) -> dict | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    head, _, rest = line.replace("\t", " ").partition(" ")
    if head == "name":
        # Verbatim: a step name is free text (a journey sentence may hold quotes or
        # apostrophes that shlex would drop or reject). One enclosing pair of
        # matching quotes is stripped so `name "tap first"` keeps working.
        text = " ".join(rest.split())
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'" and text[0] not in text[1:-1]:
            text = text[1:-1].strip()
        if not text:
            raise TrailError("name line requires text")
        return {"kind": "name", "name": text}
    try:
        tokens = shlex.split(line)
    except ValueError as exc:
        raise TrailError(f"syntax error in line: {exc}") from None
    if not tokens:
        return None

    if tokens[0] == "name":
        if len(tokens) < 2:
            raise TrailError("name line requires text")
        return {"kind": "name", "name": " ".join(tokens[1:])}

    timeout_ms = None
    if "--timeout-ms" in tokens:
        idx = tokens.index("--timeout-ms")
        if idx + 1 >= len(tokens):
            raise TrailError("missing value for --timeout-ms")
        try:
            timeout_ms = int(tokens[idx + 1])
        except ValueError:
            raise TrailError(f"invalid integer for --timeout-ms: {tokens[idx + 1]}")
        tokens = tokens[:idx] + tokens[idx + 2:]

    kind = tokens[0]
    if kind not in ACTION_KINDS:
        raise TrailError(f"unknown action kind: {kind!r}")

    explicit_predicate = False
    pred_dict: dict | None = None

    if "expect" in tokens:
        exp_idx = tokens.index("expect")
        pred_tokens = tokens[exp_idx + 1:]
        tokens = tokens[:exp_idx]
        if not pred_tokens:
            raise TrailError("expect requires a predicate")
        pred_kind = pred_tokens[0]
        if pred_kind not in PREDICATE_KINDS:
            raise TrailError(f"unknown predicate kind in expect: {pred_kind!r}")
        if pred_kind == "fixture_counter":
            if len(pred_tokens) < 2:
                raise TrailError("fixture_counter requires expected count")
            try:
                expected = int(pred_tokens[1])
            except ValueError:
                raise TrailError(f"fixture_counter requires integer, got: {pred_tokens[1]}")
            pred_dict = {"kind": pred_kind, "expected": expected}
        elif pred_kind == "text_present":
            if len(pred_tokens) < 2:
                raise TrailError("text_present requires text")
            pred_dict = {"kind": pred_kind, "text": pred_tokens[1]}
        elif pred_kind in ("ref_present", "ref_absent"):
            if len(pred_tokens) < 2:
                raise TrailError(f"{pred_kind} requires ref")
            pred_dict = {"kind": pred_kind, "ref": pred_tokens[1]}
        if timeout_ms is not None:
            pred_dict["timeout_ms"] = timeout_ms
        explicit_predicate = True

    if kind == "launch":
        fresh = True
        activity = None
        extras: dict[str, Any] = {}
        package = None
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--keep":
                fresh = False
                i += 1
            elif tok == "--activity":
                if i + 1 >= len(tokens):
                    raise TrailError("missing value for --activity")
                activity = tokens[i + 1]
                i += 2
            elif tok == "--ez":
                if i + 2 >= len(tokens):
                    raise TrailError("missing key or value for --ez")
                k = tokens[i + 1]
                v_str = tokens[i + 2].lower()
                if v_str == "true":
                    v = True
                elif v_str == "false":
                    v = False
                else:
                    raise TrailError(f"invalid boolean for --ez: {tokens[i + 2]!r}")
                extras[k] = v
                i += 3
            elif tok == "--ei":
                if i + 2 >= len(tokens):
                    raise TrailError("missing key or value for --ei")
                k = tokens[i + 1]
                try:
                    v = int(tokens[i + 2])
                except ValueError:
                    raise TrailError(f"invalid integer for --ei: {tokens[i + 2]!r}")
                extras[k] = v
                i += 3
            elif tok == "--es":
                if i + 2 >= len(tokens):
                    raise TrailError("missing key or value for --es")
                k = tokens[i + 1]
                v = tokens[i + 2]
                extras[k] = v
                i += 3
            elif not tok.startswith("--") and package is None:
                package = tok
                i += 1
            else:
                raise TrailError(f"unexpected token in launch: {tok!r}")
        if package is None:
            raise TrailError("launch requires package name")
        action = {"kind": "launch", "package": package, "fresh": fresh}
        if activity is not None:
            action["activity"] = activity
        if extras:
            action["extras"] = extras
    elif kind == "tap":
        if len(tokens) < 2:
            raise TrailError("tap requires ref, label, xy:X,Y, or pct:FX,FY")
        target = tokens[1]
        if target.startswith("label:"):
            label = target[len("label:"):]
            if not label:
                raise TrailError("tap requires non-empty label")
            action = {"kind": "tap", "label": label}
        elif target.startswith("xy:"):
            raw = target[len("xy:"):]
            parts = [p.strip() for p in raw.split(",")]
            if len(parts) != 2:
                raise TrailError(f"invalid tap xy target: {target!r}")
            try:
                x, y = int(parts[0]), int(parts[1])
            except ValueError:
                raise TrailError(f"tap xy coordinates must be integers: {target!r}") from None
            action = {"kind": "tap", "xy": [x, y]}
        elif target.startswith("pct:"):
            raw = target[len("pct:"):]
            parts = [p.strip() for p in raw.split(",")]
            if len(parts) != 2:
                raise TrailError(f"invalid tap pct target: {target!r}")
            try:
                fx, fy = float(parts[0]), float(parts[1])
            except ValueError:
                raise TrailError(f"tap pct coordinates must be floats: {target!r}") from None
            action = {"kind": "tap", "pct": [fx, fy]}
        else:
            action = {"kind": "tap", "ref": target}
    elif kind == "set_text":
        clear_first = True
        if "--no-clear" in tokens:
            clear_first = False
            tokens.remove("--no-clear")
        if len(tokens) < 3:
            raise TrailError("set_text requires ref and text")
        target = tokens[1]
        text = tokens[2]
        if target.startswith("label:"):
            label = target[len("label:"):]
            if not label:
                raise TrailError("set_text requires non-empty label")
            action = {"kind": "set_text", "label": label, "text": text, "clear_first": clear_first}
        else:
            action = {"kind": "set_text", "ref": target, "text": text, "clear_first": clear_first}
    elif kind == "key":
        if len(tokens) < 2:
            raise TrailError("key requires keycode")
        keycode = tokens[1]
        action = {"kind": "key", "keycode": keycode}
    elif kind in ("swipe", "drag"):
        default_dur = 500 if kind == "drag" else 300
        if len(tokens) >= 3 and tokens[1].startswith("pct:") and tokens[2].startswith("pct:"):
            p1 = [p.strip() for p in tokens[1][len("pct:"):].split(",")]
            p2 = [p.strip() for p in tokens[2][len("pct:"):].split(",")]
            if len(p1) != 2 or len(p2) != 2:
                raise TrailError(f"{kind} pct coordinates must be pct:FX,FY")
            try:
                fp = [float(p1[0]), float(p1[1])]
                tp = [float(p2[0]), float(p2[1])]
            except ValueError:
                raise TrailError(f"{kind} pct coordinates must be floats") from None
            duration_ms = default_dur
            if len(tokens) >= 4:
                try:
                    duration_ms = int(tokens[3])
                except ValueError:
                    raise TrailError(f"{kind} duration must be integer") from None
            action = {"kind": kind, "from_pct": fp, "to_pct": tp, "duration_ms": duration_ms}
        else:
            if len(tokens) < 5:
                raise TrailError(f"{kind} requires x1 y1 x2 y2")
            try:
                x1, y1, x2, y2 = int(tokens[1]), int(tokens[2]), int(tokens[3]), int(tokens[4])
            except ValueError:
                raise TrailError(f"{kind} coordinates must be integers") from None
            duration_ms = default_dur
            if len(tokens) >= 6:
                try:
                    duration_ms = int(tokens[5])
                except ValueError:
                    raise TrailError(f"{kind} duration must be integer") from None
            action = {"kind": kind, "from": [x1, y1], "to": [x2, y2], "duration_ms": duration_ms}
    elif kind == "sleep":
        if len(tokens) < 2:
            raise TrailError("sleep requires ms")
        try:
            ms = int(tokens[1])
        except ValueError:
            raise TrailError("sleep requires integer ms")
        action = {"kind": "sleep", "ms": ms}
    elif kind == "wait_for":
        pred_tokens = tokens[1:]
        if not pred_tokens:
            raise TrailError("wait_for requires a predicate")
        pred_kind = pred_tokens[0]
        if pred_kind not in PREDICATE_KINDS:
            raise TrailError(f"unknown predicate kind in wait_for: {pred_kind!r}")
        if pred_kind == "fixture_counter":
            if len(pred_tokens) < 2:
                raise TrailError("fixture_counter requires expected count")
            try:
                expected = int(pred_tokens[1])
            except ValueError:
                raise TrailError(f"fixture_counter requires integer, got: {pred_tokens[1]}")
            pred_dict = {"kind": pred_kind, "expected": expected}
        elif pred_kind == "text_present":
            if len(pred_tokens) < 2:
                raise TrailError("text_present requires text")
            pred_dict = {"kind": pred_kind, "text": pred_tokens[1]}
        elif pred_kind in ("ref_present", "ref_absent"):
            if len(pred_tokens) < 2:
                raise TrailError(f"{pred_kind} requires ref")
            pred_dict = {"kind": pred_kind, "ref": pred_tokens[1]}
        if timeout_ms is not None:
            pred_dict["timeout_ms"] = timeout_ms
        action = {"kind": "wait_for"}
        explicit_predicate = True
    elif kind == "resize":
        density = None
        rem_tokens = []
        i = 1
        while i < len(tokens):
            if tokens[i] == "--density":
                if i + 1 >= len(tokens):
                    raise TrailError("missing value for --density")
                try:
                    density = int(tokens[i + 1])
                except ValueError:
                    raise TrailError(f"invalid integer for --density: {tokens[i + 1]!r}")
                i += 2
            else:
                rem_tokens.append(tokens[i])
                i += 1
        if len(rem_tokens) != 1:
            raise TrailError("resize requires size or 'reset'")
        size = rem_tokens[0]
        action = {"kind": "resize", "size": size, "density": density}

    action = validate_action(action)
    if pred_dict is not None:
        pred_dict = validate_predicate(pred_dict)

    return {
        "kind": kind,
        "action": action,
        "predicate": pred_dict,
        "name": None,
        "timeout_ms": timeout_ms,
        "explicit_predicate": explicit_predicate,
    }


def parse_script(text: str) -> list[dict]:
    steps: list[dict] = []
    pending_name: str | None = None
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            parsed = parse_script_line(line)
        except TrailError as exc:
            raise TrailError(f"line {line_no}: {exc}") from None
        if parsed is None:
            continue
        if parsed["kind"] == "name":
            pending_name = parsed["name"]
            continue
        if pending_name is not None:
            parsed["name"] = pending_name
            pending_name = None
        else:
            parsed["name"] = _default_step_name(parsed["action"], parsed["predicate"])
        steps.append(parsed)
    return steps


def derive_predicate(kind: str, action: dict, observed: dict | None = None) -> dict | None:
    """Derive non-oracle predicate: set_text -> text_present, tap/key/swipe with a ref -> ref_present, else None."""
    obs = observed or {}
    timeout_ms = obs.get("timeout_ms", DEFAULT_TIMEOUT_MS)

    if kind == "set_text":
        text = action.get("text")
        if text:
            return {"kind": "text_present", "text": text, "timeout_ms": timeout_ms}
        ref = action.get("ref")
        if ref:
            return {"kind": "ref_present", "ref": ref, "timeout_ms": timeout_ms}
        return None
    if kind in ("tap", "key", "swipe", "drag"):
        ref = action.get("ref")
        if ref:
            return {"kind": "ref_present", "ref": ref, "timeout_ms": timeout_ms}
        return None
    return None
