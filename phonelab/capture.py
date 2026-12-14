"""Per-display capture threads and the capture manager that joins displays to sessions."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PIL import Image, ImageStat

from . import displays as display_model
from .adb import Adb, AdbError, PNG_SIGNATURE
from .displays import Display
from .sessions import Registry

JPEG_QUALITY = 80
ERROR_BACKOFF_S = 1.0


class CaptureError(Exception):
    """Failure to capture or decode a frame."""


class FrameSource:
    """Tiny protocol/base for per-display frame sources."""

    label: str = "unknown"

    def next_frame(self) -> tuple[bytes, bytes, int, int] | None:
        """Return (png, jpeg, width, height) for a new frame, None when no new frame yet.

        Raises CaptureError on failure.
        """
        raise NotImplementedError

    def stop(self) -> None:
        """Stop any background resources. No-op by default."""


class ScreencapSource(FrameSource):
    """Wraps adb screencap for a single display."""

    label: str = "screencap"

    def __init__(self, adb: Adb, display: Display | Callable[[], Display],
                 max_height: int = 1000, on_failure: Callable[[], None] | None = None) -> None:
        self.adb = adb
        self._display = display
        self.max_height = max_height
        self.on_failure = on_failure

    def _get_display(self) -> Display:
        return self._display() if callable(self._display) else self._display

    def next_frame(self) -> tuple[bytes, bytes, int, int] | None:
        display = self._get_display()
        try:
            png = self.adb.screencap(display.sf_id)
        except AdbError as exc:
            raise CaptureError(str(exc)) from exc
        if png is None:
            if self.on_failure is not None:
                self.on_failure()
            raise CaptureError("screencap returned no PNG")
        try:
            jpeg, width, height = _decode(png, self.max_height)
        except Exception as exc:
            raise CaptureError(f"decode failed: {exc}") from exc
        return png, jpeg, width, height

    def stop(self) -> None:
        pass


@dataclass
class Frame:
    """The latest capture of one display: full-resolution PNG plus a downscaled JPEG preview."""

    seq: int
    captured_at: float
    capture_ms: int
    png: bytes
    jpeg: bytes
    width: int
    height: int
    fps: float = 0.0


def _decode(png: bytes, max_height: int) -> tuple[bytes, int, int]:
    """JPEG preview bytes (RGB, height-capped) plus the PNG's own width and height."""
    image = Image.open(io.BytesIO(png))
    width, height = image.size
    rgb = image.convert("RGB")
    if height > max_height:
        rgb = rgb.resize((max(1, round(width * max_height / height)), max_height), Image.LANCZOS)
    out = io.BytesIO()
    rgb.save(out, format="JPEG", quality=JPEG_QUALITY)
    return out.getvalue(), width, height


class DisplayCapture(threading.Thread):
    """One capture loop per display. Skips OFF displays; records the last error."""

    def __init__(self, adb: Adb, display: Display, max_height: int = 1000, interval: float = 0.0,
                 on_failure: Callable[[], None] | None = None,
                 source: FrameSource | None = None) -> None:
        super().__init__(name=f"capture-{display.unique_id}", daemon=True)
        self.adb = adb
        self.display = display
        self.max_height = max_height
        self.interval = interval
        self.on_failure = on_failure
        self.source = source if source is not None else ScreencapSource(
            self.adb, lambda: self.display, self.max_height, self.on_failure
        )
        self.frame: Frame | None = None
        self.error: str | None = None
        self.fps = 0.0
        self.captures = 0
        self.errors = 0
        self._seq = 0
        self._times: deque[float] = deque(maxlen=10)
        self._halt = threading.Event()  # not `_stop`: that name is a Thread method used by join()

    def stop(self) -> None:
        self._halt.set()
        self.source.stop()

    def _fail(self, message: str) -> None:
        self.error = self.adb.redact(message)
        self.errors += 1
        self._halt.wait(ERROR_BACKOFF_S)

    def run(self) -> None:
        while not self._halt.is_set():
            if self.display.state == "OFF":
                self.error = "display off"
                self._halt.wait(ERROR_BACKOFF_S)
                continue
            started = time.time()
            try:
                frame_data = self.source.next_frame()
            except CaptureError as exc:
                self._fail(str(exc))
                continue
            if frame_data is None:
                self._halt.wait(0.05)
                continue
            png, jpeg, width, height = frame_data
            self._seq += 1
            self._times.append(started)
            if len(self._times) >= 2:
                span = self._times[-1] - self._times[0]
                self.fps = (len(self._times) - 1) / span if span > 0 else 0.0
            self.frame = Frame(seq=self._seq, captured_at=started, capture_ms=int((time.time() - started) * 1000),
                               png=png, jpeg=jpeg, width=width, height=height, fps=self.fps)
            self.error = None
            self.captures += 1
            if self.interval > 0:
                remaining = self.interval - (time.time() - started)
                if remaining > 0:
                    self._halt.wait(remaining)


class CaptureManager:
    """Owns one DisplayCapture per non-ignored display and re-discovers displays periodically."""

    def __init__(self, adb: Adb, registry: Registry, rediscover_every: float = 2.0, max_height: int = 1000,
                 source_factory: Callable[[Display], FrameSource | None] | None = None) -> None:
        self.adb = adb
        self.registry = registry
        self.rediscover_every = rediscover_every
        self.max_height = max_height
        self.source_factory = source_factory
        self.inventory_error: str | None = None
        self.inventories = 0
        self._threads: dict[str, DisplayCapture] = {}  # keyed by unique_id: SurfaceFlinger ids change under Cua
        self._order: list[Display] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._discovery: threading.Thread | None = None

    def start(self) -> None:
        self._stop.clear()
        self._discovery = threading.Thread(target=self._discover_loop, name="rediscover", daemon=True)
        self._discovery.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            threads = list(self._threads.values())
        for thread in threads:
            thread.stop()
        if self._discovery is not None:
            self._discovery.join(timeout=5)
        for thread in threads:
            thread.join(timeout=5)

    def _discover_loop(self) -> None:
        while not self._stop.is_set():
            self.rediscover()
            self._wake.wait(self.rediscover_every)
            self._wake.clear()

    def wake(self) -> None:
        """Ask for an immediate re-inventory (called from capture threads on failure)."""
        self._wake.set()

    def rediscover(self) -> None:
        """One inventory pass: start, update, or stop capture threads to match the device."""
        try:
            found = display_model.inventory(self.adb)
        except AdbError as exc:
            self.inventory_error = self.adb.redact(str(exc))
            return
        self.inventory_error = None
        self.inventories += 1
        wanted = [d for d in found if d.role != "ignored"]
        with self._lock:
            self._order = wanted
            seen = {d.unique_id for d in wanted}
            for display in wanted:
                thread = self._threads.get(display.unique_id)
                if thread is None:
                    source = self.source_factory(display) if self.source_factory else None
                    thread = DisplayCapture(self.adb, display, self.max_height, on_failure=self.wake, source=source)
                    self._threads[display.unique_id] = thread
                    thread.start()
                else:
                    thread.display = display  # picks up a new sf_id or an ON/OFF flip; seq continues
            for unique_id in list(self._threads):
                if unique_id not in seen:
                    self._threads.pop(unique_id).stop()

    def _snapshot(self) -> list[tuple[Display, DisplayCapture | None]]:
        with self._lock:
            return [(d, self._threads.get(d.unique_id)) for d in self._order]

    def _lookup(self, key: str) -> DisplayCapture | None:
        """Find a capture thread by SurfaceFlinger id, unique id, or `logical-<n>`."""
        with self._lock:
            for thread in self._threads.values():
                d = thread.display
                if key in (d.sf_id, d.unique_id) or (d.logical_id is not None and key == f"logical-{d.logical_id}"):
                    return thread
        return None

    def frame(self, key: str) -> Frame | None:
        thread = self._lookup(key)
        return thread.frame if thread else None

    def frames(self) -> list[tuple[Display, Frame | None]]:
        return [(d, t.frame if t else None) for d, t in self._snapshot()]

    def sessions_now(self, now: float | None = None) -> dict[int, dict]:
        """Active registry records keyed by logical display id, with the decayed lease added."""
        now = time.time() if now is None else now
        return {lid: {**rec.to_json(), "lease_remaining_now_ms": rec.lease_remaining_now(now)}
                for lid, rec in self.registry.by_display().items()}

    def state(self) -> dict:
        """The `displays` part of GET /api/state plus manager diagnostics."""
        now = time.time()
        sessions = self.sessions_now(now)
        out = []
        for display, thread in self._snapshot():
            frame = thread.frame if thread else None
            entry = {
                "sf_id": display.sf_id, "unique_id": display.unique_id, "logical_id": display.logical_id, "name": display.name,
                "kind": display.kind, "role": display.role, "state": display.state,
                "width": display.width, "height": display.height,
                "status_bar_px": display.status_bar_px,
                "seq": frame.seq if frame else None,
                "captured_at": frame.captured_at if frame else None,
                "capture_ms": frame.capture_ms if frame else None,
                "fps": round(thread.fps, 2) if thread else 0.0,
                "error": thread.error if thread else None,
                "captures": thread.captures if thread else 0,
                "errors": thread.errors if thread else 0,
                "session": None,
                "source": thread.source.label if thread else None,
            }
            if display.role == "agent":
                match = sessions.get(display.logical_id) if display.logical_id is not None else None
                entry["session"] = match if match else {"state": "unknown"}
            out.append(entry)
        return {"displays": out, "inventory_error": self.inventory_error, "inventories": self.inventories}


def strip_png_prefix(data: bytes) -> tuple[bytes, bool]:
    """Strip any text/warning prefix before the PNG signature and validate IHDR/IEND chunks.

    Returns `(clean_png, had_prefix)`. Raises `CaptureError` if the payload is not a valid PNG.
    """
    if not data:
        raise CaptureError("screencap returned empty output")
    idx = data.find(PNG_SIGNATURE)
    if idx < 0:
        raise CaptureError("no PNG signature found in screencap output")
    had_prefix = idx > 0
    stripped = data[idx:]
    if len(stripped) < 45:
        raise CaptureError("truncated PNG payload (missing IHDR/IEND)")
    pos = len(PNG_SIGNATURE)
    has_ihdr = False
    has_iend = False
    while pos + 12 <= len(stripped):
        length = int.from_bytes(stripped[pos:pos + 4], "big")
        ctype = stripped[pos + 4:pos + 8]
        chunk_end = pos + 12 + length
        if chunk_end > len(stripped):
            break
        if pos == len(PNG_SIGNATURE) and ctype == b"IHDR" and length == 13:
            has_ihdr = True
        if ctype == b"IEND" and length == 0:
            has_iend = True
            stripped = stripped[:chunk_end]
            break
        pos = chunk_end
    if not (has_ihdr and has_iend):
        raise CaptureError("corrupt or truncated PNG (missing IHDR/IEND)")
    return stripped, had_prefix


def analyze_frame_nonblack(
    png: bytes,
    *,
    min_bytes: int = 10_000,
    min_luma_mean: float = 3.0,
    min_luma_std: float = 1.0,
    min_unique_colors: int = 8,
) -> dict:
    """Analyze a PNG frame to verify it is non-black / non-blank."""
    clean_png, _ = strip_png_prefix(png)
    byte_size = len(clean_png)
    with Image.open(io.BytesIO(clean_png)) as img:
        width, height = img.size
        luma_stat = ImageStat.Stat(img.convert("L"))
        luma_mean = float(luma_stat.mean[0])
        luma_std = float(luma_stat.stddev[0])
        max_colors = max(4096, int(min_unique_colors))
        colors = img.convert("RGB").getcolors(maxcolors=max_colors)
        if colors is None:
            unique_colors = max_colors + 1
            unique_capped = True
        else:
            unique_colors = len(colors)
            unique_capped = False

    reasons: list[str] = []
    if byte_size < min_bytes:
        reasons.append(f"bytes {byte_size} < min_bytes {min_bytes}")
    if luma_mean < min_luma_mean:
        reasons.append(f"luma_mean {luma_mean:.2f} < min_luma_mean {min_luma_mean}")
    if luma_std < min_luma_std:
        reasons.append(f"luma_std {luma_std:.2f} < min_luma_std {min_luma_std}")
    if unique_colors < min_unique_colors:
        reasons.append(f"unique_colors {unique_colors} < min_unique_colors {min_unique_colors}")

    passed = len(reasons) == 0
    return {
        "ok": passed,
        "nonblack": passed,
        "width": width,
        "height": height,
        "bytes": byte_size,
        "luma_mean": round(luma_mean, 4),
        "luma_std": round(luma_std, 4),
        "unique_colors": unique_colors,
        "unique_colors_capped": unique_capped,
        "reasons": reasons,
    }


def _crop_top_rows(png: bytes, crop_px: int) -> bytes:
    with Image.open(io.BytesIO(png)) as img:
        w, h = img.size
        crop = max(0, min(int(crop_px), h - 1))
        if crop <= 0:
            return png
        cropped = img.crop((0, crop, w, h))
        out = io.BytesIO()
        cropped.save(out, format="PNG")
        return out.getvalue()


def _grab_raw_screencap(adb: Adb, sf_id: str) -> bytes:
    if hasattr(adb, "exec_out"):
        raw = adb.exec_out("screencap", "-p", "-d", sf_id)
        if isinstance(raw, (bytes, bytearray)) and raw:
            return bytes(raw)
    if hasattr(adb, "screencap"):
        raw = adb.screencap(sf_id)
        if isinstance(raw, (bytes, bytearray)) and raw:
            return bytes(raw)
    raise CaptureError("screencap returned no PNG")


def _capture_output_paths(
    out_path: str | Path | None,
    device_dir: Path | None,
    display: Display,
    burst: int,
) -> tuple[list[Path], Path]:
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
    panel_tag = display.panel_role or display.role or "display"
    if out_path is not None:
        base = Path(out_path)
        if burst == 1:
            return [base], base.with_suffix(".json")
        if base.suffix.lower() == ".png":
            frames = [base.with_name(f"{base.stem}-{i + 1:03d}.png") for i in range(burst)]
            return frames, base.with_suffix(".json")
        frames = [base / f"frame-{i + 1:03d}.png" for i in range(burst)]
        return frames, base / "capture.json"

    root = (Path(device_dir) / "captures") if device_dir else Path("captures")
    if burst == 1:
        png_path = root / f"capture-{panel_tag}-{stamp}.png"
        return [png_path], png_path.with_suffix(".json")
    burst_dir = root / f"capture-{panel_tag}-{stamp}"
    frames = [burst_dir / f"frame-{i + 1:03d}.png" for i in range(burst)]
    return frames, burst_dir / "capture.json"


def capture_still(
    adb: Adb,
    *,
    display_selector: str | int | None = None,
    out_path: str | Path | None = None,
    assert_nonblack: bool = False,
    min_bytes: int = 10_000,
    crop_status_bar: bool = False,
    burst: int = 1,
    interval_ms: int = 500,
    displays: list[Display] | None = None,
    device_dir: Path | None = None,
) -> dict:
    """Capture one or a burst of verified PNG stills from a resolved display and write a JSON manifest."""
    redact = getattr(adb, "redact", lambda s: s)
    try:
        all_displays = displays if displays is not None else display_model.inventory(adb)
        display = display_model.resolve_display(all_displays, display_selector)
    except (AdbError, ValueError) as exc:
        return {"ok": False, "error": redact(str(exc)), "exit_code": 1}

    if display.state == "OFF":
        return {
            "ok": False,
            "error": redact(f"display {display.name!r} (logical {display.logical_id}) is OFF"),
            "display": display_model.to_json(display),
            "exit_code": 1,
        }

    burst_n = max(1, int(burst))
    crop_px = int(display.status_bar_px or 0) if crop_status_bar else 0
    frame_paths, manifest_path = _capture_output_paths(out_path, device_dir, display, burst_n)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)

    frames_meta: list[dict] = []
    all_ok = True
    errors: list[str] = []

    for idx, fpath in enumerate(frame_paths):
        if idx > 0 and interval_ms > 0:
            time.sleep(interval_ms / 1000.0)
        t0 = time.time()
        try:
            raw = _grab_raw_screencap(adb, display.sf_id)
            png_bytes, had_prefix = strip_png_prefix(raw)
        except (AdbError, CaptureError) as exc:
            msg = redact(str(exc))
            all_ok = False
            errors.append(msg)
            frames_meta.append({"index": idx, "ok": False, "error": msg, "path": redact(str(fpath))})
            continue

        if crop_px > 0:
            png_bytes = _crop_top_rows(png_bytes, crop_px)

        analysis = analyze_frame_nonblack(png_bytes, min_bytes=min_bytes)
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_bytes(png_bytes)
        sha = hashlib.sha256(png_bytes).hexdigest()
        frame_ok = True
        if assert_nonblack and not analysis["ok"]:
            frame_ok = False
            all_ok = False
            errors.extend(analysis["reasons"])

        frames_meta.append({
            "index": idx,
            "ok": frame_ok,
            "path": redact(str(fpath)),
            "sha256": sha,
            "had_prefix": had_prefix,
            "capture_ms": int((time.time() - t0) * 1000),
            **analysis,
        })

    result = {
        "schema": "phone-lab.capture.v1",
        "ok": all_ok,
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "display": display_model.to_json(display),
        "crop_status_bar_px": crop_px,
        "assert_nonblack": bool(assert_nonblack),
        "min_bytes": int(min_bytes),
        "burst": burst_n,
        "frames": frames_meta,
        "path": redact(str(frame_paths[0])),
        "manifest_path": redact(str(manifest_path)),
        "exit_code": 0 if all_ok else 1,
    }
    if errors:
        result["error"] = redact("; ".join(dict.fromkeys(errors)))

    manifest_path.write_text(redact(json.dumps(result, indent=2)))
    return result


def register_capture_cli(subparsers: argparse._SubParsersAction, device_parent: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Register the `capture` subcommand and return its parser."""
    cap = subparsers.add_parser(
        "capture",
        help="capture one or a burst of still PNGs from a display",
        parents=[device_parent],
    )
    cap.add_argument("--display", default=None, help="display selector: active, inner, cover, agent, logical id, or sf_id")
    cap.add_argument("--out", default=None, help="output PNG path (or directory for burst)")
    cap.add_argument("--assert-nonblack", action="store_true", help="fail if captured frame looks black/blank")
    cap.add_argument("--min-bytes", type=int, default=10_000, help="minimum PNG byte size for --assert-nonblack")
    cap.add_argument("--crop-status-bar", action="store_true", help="crop display status_bar_px from top of PNG")
    cap.add_argument("--burst", type=int, default=1, help="number of frames to capture")
    cap.add_argument("--interval-ms", type=int, default=500, help="delay between burst frames in ms")
    if "--json" not in cap._option_string_actions:
        cap.add_argument("--json", action="store_true", help="print result JSON to stdout")
    if "--runs-dir" not in cap._option_string_actions:
        cap.add_argument("--runs-dir", default="runs/phone-lab-runs")
    if "--device-tag" not in cap._option_string_actions:
        cap.add_argument("--device-tag", help="override the device tag (derived from model by default)")
    return cap


def handle_capture_cli(args: argparse.Namespace, adb: Adb, device_dir: Path) -> int:
    """Execute `phonelab capture` and return the process exit code."""
    redact = getattr(adb, "redact", lambda s: s)
    result = capture_still(
        adb,
        display_selector=args.display,
        out_path=args.out,
        assert_nonblack=args.assert_nonblack,
        min_bytes=args.min_bytes,
        crop_status_bar=args.crop_status_bar,
        burst=args.burst,
        interval_ms=args.interval_ms,
        device_dir=device_dir,
    )
    if args.json:
        print(redact(json.dumps(result, indent=2)))
    elif result.get("ok"):
        for f in result.get("frames", []):
            print(redact(f"{f['path']} ({f['width']}x{f['height']}, {f['bytes']} bytes)"))
    else:
        import sys
        print(redact(f"error: {result.get('error', 'capture failed')}"), file=sys.stderr)
    return int(result.get("exit_code", 0 if result.get("ok") else 1))
