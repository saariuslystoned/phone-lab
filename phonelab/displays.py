"""Display model: join SurfaceFlinger ids (screencap) with logical ids (input, Cua) on uniqueId."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from .adb import Adb

ROLE_ORDER = {"human": 0, "agent": 1, "ignored": 2}
AGENT_DISPLAY_NAMES = {"Cua agent"}


@dataclass
class Display:
    sf_id: str
    unique_id: str
    name: str
    kind: str
    logical_id: int | None
    width: int | None
    height: int | None
    state: str
    owner: str | None
    status_bar_px: int
    role: str
    active: bool | None = None
    panel_role: str | None = None


_SF_LINE = re.compile(r'^Display (\d+) \((HWC display \d+|Virtual display)\):(.*)$', re.M)
_VIEWPORT = re.compile(r'DisplayViewport\{([^}]*)\}')
_DEVICE = re.compile(r'DisplayDeviceInfo\{"([^"]+)": uniqueId="([^"]+)", (\d+) x (\d+),(.*)$', re.M)
_LOGICAL_HEAD = re.compile(r'Logical Displays: size=(\d+)')
_LOGICAL_ID = re.compile(r'^\s*mDisplayId=(\d+)\s*$', re.M)
_BASE_INFO = re.compile(r'mBaseDisplayInfo=DisplayInfo\{"([^"]+)", displayId (\d+),[^\n]*?uniqueId "([^"]+)"')


def parse_surfaceflinger(text: str) -> list[dict]:
    """Entries of `dumpsys SurfaceFlinger --display-id`."""
    out = []
    for sf_id, kind, rest in _SF_LINE.findall(text):
        name = re.search(r'displayName="([^"]*)"', rest)
        unique = re.search(r'uniqueId="([^"]*)"', rest)
        physical = kind.startswith("HWC")
        out.append({
            "sf_id": sf_id,
            "kind": "physical" if physical else "virtual",
            "name": name.group(1) if name else "",
            "unique_id": f"local:{sf_id}" if physical else (unique.group(1) if unique else ""),
        })
    return out


def parse_dumpsys_display(text: str) -> dict[str, dict]:
    """Per uniqueId: name, size, state, owner, status-bar inset, logical id, active (from `dumpsys display`)."""
    info: dict[str, dict] = {}

    def _ensure(unique: str, name: str = "") -> dict:
        return info.setdefault(unique, {
            "name": name, "width": None, "height": None, "state": "UNKNOWN",
            "owner": None, "status_bar_px": 0, "logical_id": None, "active": None,
        })

    for name, unique, width, height, rest in _DEVICE.findall(text):
        state = re.search(r'\bstate (\w+)', rest)
        owner = re.search(r'\bowner (\S+) \(uid', rest)
        inset = re.search(r'insets=Rect\(\d+, (\d+) - \d+, \d+\)', rest)
        info[unique] = {
            "name": name, "width": int(width), "height": int(height),
            "state": state.group(1) if state else "UNKNOWN",
            "owner": owner.group(1) if owner else None,
            "status_bar_px": int(inset.group(1)) if inset else 0,
            "logical_id": None,
            "active": None,
        }
    for vp in _VIEWPORT.findall(text):
        unique_m = re.search(r"uniqueId=['\"]([^'\"]+)['\"]", vp)
        if not unique_m:
            continue
        unique = unique_m.group(1)
        entry = _ensure(unique)
        active_m = re.search(r'\bisActive=(true|false)\b', vp)
        if active_m:
            entry["active"] = active_m.group(1) == "true"
        did_m = re.search(r'\bdisplayId=(\d+)\b', vp)
        if did_m and entry["logical_id"] is None:
            entry["logical_id"] = int(did_m.group(1))
    head = _LOGICAL_HEAD.search(text)
    if head:
        block = text[head.end():]
        id_lines = list(_LOGICAL_ID.finditer(block))
        for i, entry in enumerate(id_lines[: int(head.group(1))]):
            end = id_lines[i + 1].start() if i + 1 < len(id_lines) else len(block)
            base = _BASE_INFO.search(block, entry.end(), end)
            if not base:
                continue
            name, logical, unique = base.group(1), int(base.group(2)), base.group(3)
            rec = _ensure(unique, name=name)
            if not rec["name"]:
                rec["name"] = name
            rec["logical_id"] = logical
    return info


def _role(kind: str, name: str) -> str:
    if kind == "physical":
        return "human"
    return "agent" if name in AGENT_DISPLAY_NAMES else "ignored"


def _name_panel_hint(name: str) -> str | None:
    low = (name or "").casefold()
    if "inner" in low or "main" in low:
        return "inner"
    if "outer" in low or "cover" in low or "front" in low:
        return "cover"
    return None


def _assign_panel_roles(displays: list[Display]) -> list[str]:
    """Compute panel_role ('inner'|'cover'|'primary'|'agent'|'ignored') for each display in order."""
    physical_idx = [i for i, d in enumerate(displays) if d.kind == "physical"]
    roles = [""] * len(displays)
    for i, d in enumerate(displays):
        if d.kind != "physical":
            roles[i] = "agent" if d.role == "agent" else "ignored"
    if len(physical_idx) == 1:
        idx = physical_idx[0]
        roles[idx] = _name_panel_hint(displays[idx].name) or "primary"
    elif len(physical_idx) >= 2:
        unresolved: list[int] = []
        has_inner = False
        for idx in physical_idx:
            hint = _name_panel_hint(displays[idx].name)
            if hint is not None:
                roles[idx] = hint
                if hint == "inner":
                    has_inner = True
            else:
                unresolved.append(idx)
        if unresolved:
            unresolved.sort(key=lambda idx: (
                -((displays[idx].width or 0) * (displays[idx].height or 0)),
                0 if displays[idx].logical_id == 0 else 1,
                displays[idx].logical_id if displays[idx].logical_id is not None else 1 << 30,
            ))
            for idx in unresolved:
                if not has_inner:
                    roles[idx] = "inner"
                    has_inner = True
                else:
                    roles[idx] = "cover"
    return roles


def _panel_roles_map(displays: list[Display]) -> dict[int, str]:
    inferred = _assign_panel_roles(displays)
    return {
        id(d): (d.panel_role if d.panel_role is not None else inferred[i])
        for i, d in enumerate(displays)
    }


def _is_panel_on(display: Display) -> bool:
    if display.state == "OFF":
        return False
    if display.active is not None:
        return bool(display.active)
    return display.state == "ON"


def join(sf: list[dict], dd: dict[str, dict]) -> list[Display]:
    displays = []
    for entry in sf:
        meta = dd.get(entry["unique_id"], {})
        name = meta.get("name") or entry["name"]
        displays.append(Display(
            sf_id=entry["sf_id"], unique_id=entry["unique_id"], name=name, kind=entry["kind"],
            logical_id=meta.get("logical_id"), width=meta.get("width"), height=meta.get("height"),
            state=meta.get("state", "UNKNOWN"), owner=meta.get("owner"),
            status_bar_px=meta.get("status_bar_px", 0) if entry["kind"] == "physical" else 0,
            role=_role(entry["kind"], name),
            active=meta.get("active"),
        ))
    roles = _assign_panel_roles(displays)
    for d, panel_role in zip(displays, roles):
        d.panel_role = panel_role
    displays.sort(key=lambda d: (ROLE_ORDER[d.role], d.logical_id if d.logical_id is not None else 1 << 30))
    return displays


def detect_posture(displays: list[Display]) -> dict:
    """Detect foldable hardware & active panel posture from display inventory."""
    roles = _panel_roles_map(displays)
    physical = [d for d in displays if d.kind == "physical"]
    foldable = len(physical) >= 2 or any(roles[id(d)] in ("inner", "cover") for d in physical)
    on_panels = [d for d in physical if _is_panel_on(d)]

    if not on_panels:
        return {
            "foldable": foldable,
            "posture": "off",
            "active_panel": None,
            "active_display": None,
        }

    if len(on_panels) >= 2:
        preferred = sorted(
            on_panels,
            key=lambda d: (
                0 if roles[id(d)] == "inner" else (1 if roles[id(d)] == "primary" else 2),
                d.logical_id if d.logical_id is not None else 1 << 30,
            ),
        )[0]
        return {
            "foldable": True,
            "posture": "dual",
            "active_panel": roles[id(preferred)],
            "active_display": preferred,
        }

    chosen = on_panels[0]
    chosen_role = roles[id(chosen)]
    if not foldable:
        posture = "flat"
    elif chosen_role == "cover":
        posture = "folded"
    else:
        posture = "unfolded"
    return {
        "foldable": foldable,
        "posture": posture,
        "active_panel": chosen_role,
        "active_display": chosen,
    }


def resolve_display(displays: list[Display], selector: str | int | None = None) -> Display:
    """Resolve a display by selector: None/'active', 'cover'/'outer', 'inner', 'primary', 'agent', logical id, or sf_id."""
    if not displays:
        raise ValueError("no displays available")
    roles = _panel_roles_map(displays)

    if selector is None or (isinstance(selector, str) and selector.strip().casefold() in ("", "active", "auto")):
        posture = detect_posture(displays)
        if posture["active_display"] is not None:
            return posture["active_display"]
        raise ValueError("no active physical display is ON")

    if isinstance(selector, int) and not isinstance(selector, bool):
        for d in displays:
            if d.logical_id == selector:
                return d
        raise ValueError(f"no display with logical id {selector}")

    if not isinstance(selector, str):
        raise ValueError(f"unsupported display selector: {selector!r}")

    sel = selector.strip()
    low = sel.casefold()

    def _pick_prefer_on(candidates: list[Display], label: str) -> Display:
        if not candidates:
            raise ValueError(f"no {label} display found")
        on = [d for d in candidates if _is_panel_on(d)]
        return on[0] if on else candidates[0]

    if low in ("cover", "outer"):
        return _pick_prefer_on([d for d in displays if roles[id(d)] == "cover"], "cover")
    if low in ("inner", "main"):
        return _pick_prefer_on([d for d in displays if roles[id(d)] == "inner"], "inner")
    if low == "primary":
        return _pick_prefer_on([d for d in displays if roles[id(d)] == "primary"], "primary")
    if low == "human":
        posture = detect_posture(displays)
        if posture["active_display"] is not None:
            return posture["active_display"]
        return _pick_prefer_on([d for d in displays if d.role == "human"], "human")
    if low == "agent":
        return _pick_prefer_on([d for d in displays if d.role == "agent" or roles[id(d)] == "agent"], "agent")

    if low.startswith("logical-"):
        tail = sel[8:]
        if tail.isdigit():
            lid = int(tail)
            for d in displays:
                if d.logical_id == lid:
                    return d
        raise ValueError(f"no display matching {selector!r}")

    if low.startswith("sf:"):
        sf_val = sel[3:]
        for d in displays:
            if d.sf_id == sf_val:
                return d
        raise ValueError(f"no display with SurfaceFlinger id {sf_val!r}")

    if sel.isdigit():
        lid = int(sel)
        for d in displays:
            if d.logical_id == lid:
                return d
        for d in displays:
            if d.sf_id == sel:
                return d
        raise ValueError(f"no display with logical or SurfaceFlinger id {sel!r}")

    for d in displays:
        if d.sf_id == sel or d.unique_id == sel:
            return d

    raise ValueError(f"display {selector!r} not found")


def inventory(adb: Adb) -> list[Display]:
    return join(parse_surfaceflinger(adb.shell("dumpsys", "SurfaceFlinger", "--display-id")),
                parse_dumpsys_display(adb.shell("dumpsys", "display")))


def to_json(display: Display) -> dict:
    return asdict(display)
