"""Zero-a11y fallback: `uiautomator dump` XML parser (ET + dual-quote fallback) -> phone-lab tree dict."""
from __future__ import annotations

import html
import re
import time
import xml.etree.ElementTree as ET
from typing import Any

from .adb import Adb, AdbError
from .refs import assign_refs

ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_BOUNDS_PAIR_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_BOUNDS_QUAD_RE = re.compile(r"\[(-?\d+),(-?\d+),(-?\d+),(-?\d+)\]")
_TAG_RE = re.compile(r"<(/?)node(?:\s+(.*?))?\s*(/?)>(?=\s*(?:<|$))", re.S)
_ATTR_RE = re.compile(r"""([\w:-]+)\s*=\s*(?:"(.*?)"|'(.*?)')(?=\s+[\w:-]+\s*=|\s*$)""", re.S)


class UiautomatorError(Exception):
    """uiautomator dump or XML parse failure. Messages are redacted."""


def strip_zero_width(text: str) -> str:
    """Remove zero-width characters (U+200B, U+200C, U+200D, U+FEFF)."""
    return ZERO_WIDTH_RE.sub("", text)


def parse_bounds(raw: str | None) -> list[int] | None:
    """Parse Android `[l,t][r,b]` or `[l,t,r,b]` bounds string into `[l, t, r, b]`."""
    if not raw:
        return None
    text = raw.strip()
    m = _BOUNDS_PAIR_RE.search(text) or _BOUNDS_QUAD_RE.search(text)
    if not m:
        return None
    return [int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))]


def _bool_attr(attrs: dict[str, str], key: str, default: bool = False) -> bool:
    val = attrs.get(key)
    if val is None:
        return default
    return val.strip().lower() == "true"


def _opt_str(attrs: dict[str, str], key: str) -> str | None:
    val = attrs.get(key)
    if val is None:
        return None
    cleaned = strip_zero_width(val)
    return cleaned if cleaned != "" else None


def _build_node(idx: int, parent: int | None, win_idx: int, depth: int, attrs: dict[str, str]) -> dict[str, Any]:
    text = _opt_str(attrs, "text")
    desc = _opt_str(attrs, "content-desc")
    bounds = parse_bounds(attrs.get("bounds")) or [0, 0, 0, 0]
    if "visible-to-user" in attrs:
        visible = _bool_attr(attrs, "visible-to-user", True)
    elif "visible" in attrs:
        visible = _bool_attr(attrs, "visible", True)
    else:
        visible = True

    return {
        "i": idx,
        "parent": parent,
        "w": win_idx,
        "depth": depth,
        "class": _opt_str(attrs, "class"),
        "package": _opt_str(attrs, "package"),
        "id": _opt_str(attrs, "resource-id"),
        "text": text,
        "desc": desc,
        "text_len": len(text) if text else 0,
        "bounds": bounds,
        "clickable": _bool_attr(attrs, "clickable"),
        "long_clickable": _bool_attr(attrs, "long-clickable"),
        "editable": _bool_attr(attrs, "editable"),
        "checkable": _bool_attr(attrs, "checkable"),
        "checked": _bool_attr(attrs, "checked"),
        "enabled": _bool_attr(attrs, "enabled", True),
        "focusable": _bool_attr(attrs, "focusable"),
        "focused": _bool_attr(attrs, "focused"),
        "visible": visible,
        "scrollable": _bool_attr(attrs, "scrollable"),
    }


def _extract_xml_slice(raw_xml: str) -> str:
    cleaned = strip_zero_width(raw_xml).strip()
    start = cleaned.find("<?xml")
    if start == -1:
        start = cleaned.find("<hierarchy")
    if start == -1:
        start = cleaned.find("<node")
    if start > 0:
        cleaned = cleaned[start:]
    end_marker = "</hierarchy>"
    end = cleaned.rfind(end_marker)
    if end != -1:
        cleaned = cleaned[: end + len(end_marker)]
    return cleaned


def _parse_with_et(xml_text: str) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_text)
    raw_nodes: list[dict[str, Any]] = []

    def walk(elem: ET.Element, parent_idx: int | None, win_idx: int, depth: int) -> None:
        nonlocal raw_nodes
        if elem.tag == "hierarchy":
            for child_win, child in enumerate(list(elem)):
                walk(child, None, child_win, 0)
            return
        if elem.tag != "node":
            for child in list(elem):
                walk(child, parent_idx, win_idx, depth)
            return
        idx = len(raw_nodes)
        attrs = {k: strip_zero_width(v) for k, v in elem.attrib.items()}
        node = _build_node(idx, parent_idx, win_idx, depth, attrs)
        raw_nodes.append(node)
        for child in list(elem):
            walk(child, idx, win_idx, depth + 1)

    walk(root, None, 0, 0)
    return raw_nodes


def _parse_with_regex(xml_text: str) -> list[dict[str, Any]]:
    raw_nodes: list[dict[str, Any]] = []
    stack: list[tuple[int, int, int]] = []  # (node_idx, win_idx, depth)
    next_win = 0

    for match in _TAG_RE.finditer(xml_text):
        closing, attr_str, self_closing = match.group(1), match.group(2) or "", match.group(3)
        if closing:
            if stack:
                stack.pop()
            continue

        attrs: dict[str, str] = {}
        for am in _ATTR_RE.finditer(attr_str):
            key = am.group(1)
            val = am.group(2) if am.group(2) is not None else (am.group(3) or "")
            attrs[key] = strip_zero_width(html.unescape(val))

        if stack:
            parent_idx, win_idx, parent_depth = stack[-1]
            depth = parent_depth + 1
        else:
            parent_idx = None
            win_idx = next_win
            next_win += 1
            depth = 0

        idx = len(raw_nodes)
        node = _build_node(idx, parent_idx, win_idx, depth, attrs)
        raw_nodes.append(node)
        if not self_closing:
            stack.append((idx, win_idx, depth))

    if not raw_nodes and "<hierarchy" not in xml_text:
        raise UiautomatorError("uiautomator output contained no <hierarchy> or <node> tags")
    return raw_nodes


def _synthesize_windows(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    roots: dict[int, dict[str, Any]] = {}
    focused_wins: set[int] = set()
    for node in nodes:
        w = int(node.get("w", 0))
        if node.get("parent") is None and w not in roots:
            roots[w] = node
        if node.get("focused"):
            focused_wins.add(w)

    windows: list[dict[str, Any]] = []
    app_focused_assigned = False
    for w in sorted(roots):
        root = roots[w]
        pkg = root.get("package")
        is_system = pkg == "com.android.systemui"
        type_name = "system" if is_system else "application"
        is_focused = (w in focused_wins) and not is_system
        if is_focused:
            app_focused_assigned = True
        windows.append({
            "w": w,
            "type_name": type_name,
            "package": pkg,
            "bounds": list(root.get("bounds") or [0, 0, 0, 0]),
            "focused": is_focused,
            "active": is_focused,
        })

    if not app_focused_assigned:
        for win in windows:
            if win["type_name"] == "application":
                win["focused"] = True
                win["active"] = True
                break
    return windows


def parse_uiautomator_xml(xml_text: str, *, logical_id: int = 0) -> dict[str, Any]:
    """Parse `uiautomator dump` XML into a `phone-lab` tree dict with assigned refs."""
    if not isinstance(xml_text, str) or not xml_text.strip():
        raise UiautomatorError("empty uiautomator XML")

    cleaned = _extract_xml_slice(xml_text)
    if not cleaned:
        raise UiautomatorError("empty uiautomator XML")

    try:
        nodes = _parse_with_et(cleaned)
    except ET.ParseError:
        nodes = _parse_with_regex(cleaned)

    windows = _synthesize_windows(nodes)
    tree: dict[str, Any] = {
        "ok": True,
        "source": "uiautomator",
        "display_id": int(logical_id),
        "windows": windows,
        "nodes": nodes,
    }
    assign_refs(tree)
    return tree


from contextlib import nullcontext
from pathlib import Path
from typing import Any


def dump_uiautomator_tree(
    adb: Adb,
    *,
    logical_id: int = 0,
    device_path: str = "/data/local/tmp/phonelab_a11y.xml",
    timeout: float = 15.0,
    lock_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run `adb shell uiautomator dump`, parse XML into a phone-lab tree dict, and always remove the temp file.

    Serializes UiAutomation access per device even within an active exclusive lease whenever a lock root
    or device lock key is active.
    """
    import os
    from .lock import uiautomation_guard

    has_device_identity = bool(
        getattr(adb, "lock_key", "") or getattr(adb, "device_codename", "")
    )
    use_guard = bool(lock_dir is not None or os.environ.get("PHONELAB_LOCK_DIR") or has_device_identity)
    guard_ctx = uiautomation_guard(adb, lock_dir=lock_dir) if use_guard else nullcontext()

    t0 = time.monotonic()
    with guard_ctx:
        try:
            dump_out = adb.shell("uiautomator", "dump", device_path, timeout=timeout)
            if dump_out and "ERROR:" in dump_out:
                raise UiautomatorError(adb.redact(f"uiautomator dump failed: {dump_out.strip()[:200]}"))
            xml_text = adb.shell("cat", device_path, timeout=timeout)
        except AdbError as exc:
            raise UiautomatorError(adb.redact(str(exc))) from None
        finally:
            try:
                adb.shell("rm", "-f", device_path, timeout=5.0)
            except Exception:
                pass

    tree = parse_uiautomator_xml(xml_text, logical_id=logical_id)
    tree["cost_ms"] = round((time.monotonic() - t0) * 1000)
    return tree


class UiautomatorDumper:
    """TreeDumper-compatible adapter backed by `dump_uiautomator_tree`."""

    def __init__(
        self,
        adb: Adb,
        *,
        device_path: str = "/data/local/tmp/phonelab_a11y.xml",
        lock_dir: str | Path | None = None,
    ) -> None:
        self.adb = adb
        self.device_path = device_path
        self.lock_dir = lock_dir

    def start(self) -> dict[str, Any]:
        return {"ok": True, "source": "uiautomator"}

    def stop(self) -> None:
        return None

    def tree(self, logical_id: int) -> dict[str, Any]:
        try:
            return dump_uiautomator_tree(
                self.adb,
                logical_id=logical_id,
                device_path=self.device_path,
                lock_dir=self.lock_dir,
            )
        except UiautomatorError as exc:
            return {"ok": False, "source": "uiautomator", "display_id": logical_id, "error": self.adb.redact(str(exc))}
