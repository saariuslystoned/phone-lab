"""Deterministic contact-sheet and frame sidecar telemetry stamping (zero OCR).

Joins captured frames + per-frame sidecar JSON metadata to a
`phonelab.telemetry.v1` JSONL timeline and stamps a crisp, human-readable
telemetry strip onto each frame and onto a tiled contact sheet.

Re-stamping the same inputs always produces byte-identical output:
- No wall-clock timestamps, random IDs, or non-deterministic PNG headers.
- Uses Pillow when installed (deterministic PNG export), with a pure-stdlib
  P6 PPM renderer + built-in 5x7 bitmap font fallback so stamping works
  without optional dependencies.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

try:
    from PIL import Image, ImageDraw, ImageFont

    _HAS_PIL = True
except ImportError:  # pragma: no cover - tested via explicit backend="ppm"
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]
    _HAS_PIL = False

STAMP_MANIFEST_SCHEMA = "phonelab.telemetry.stamp.v1"
_FRAME_EXTS = (".png", ".ppm")

# Compact 5x7 uppercase bitmap font (row-major, 5 bits per row, MSB left).
_GLYPHS_5X7: dict[str, tuple[int, ...]] = {
    " ": (0, 0, 0, 0, 0, 0, 0),
    "-": (0, 0, 0, 31, 0, 0, 0),
    ".": (0, 0, 0, 0, 0, 12, 12),
    ",": (0, 0, 0, 0, 4, 4, 8),
    ":": (0, 12, 12, 0, 12, 12, 0),
    "/": (1, 2, 4, 4, 8, 16, 0),
    "=": (0, 31, 0, 31, 0, 0, 0),
    "|": (4, 4, 4, 4, 4, 4, 4),
    "+": (0, 4, 4, 31, 4, 4, 0),
    "%": (24, 25, 2, 4, 8, 19, 3),
    "_": (0, 0, 0, 0, 0, 0, 31),
    "(": (2, 4, 8, 8, 8, 4, 2),
    ")": (8, 4, 2, 2, 2, 4, 8),
    "?": (14, 17, 1, 2, 4, 0, 4),
    "0": (14, 17, 19, 21, 25, 17, 14),
    "1": (4, 12, 4, 4, 4, 4, 14),
    "2": (14, 17, 1, 6, 8, 16, 31),
    "3": (30, 1, 1, 14, 1, 1, 30),
    "4": (2, 6, 10, 18, 31, 2, 2),
    "5": (31, 16, 30, 1, 1, 17, 14),
    "6": (14, 16, 30, 17, 17, 17, 14),
    "7": (31, 1, 2, 4, 8, 8, 8),
    "8": (14, 17, 17, 14, 17, 17, 14),
    "9": (14, 17, 17, 15, 1, 2, 12),
    "A": (14, 17, 17, 31, 17, 17, 17),
    "B": (30, 17, 17, 30, 17, 17, 30),
    "C": (14, 17, 16, 16, 16, 17, 14),
    "D": (28, 18, 17, 17, 17, 18, 28),
    "E": (31, 16, 16, 30, 16, 16, 31),
    "F": (31, 16, 16, 30, 16, 16, 16),
    "G": (14, 17, 16, 23, 17, 17, 15),
    "H": (17, 17, 17, 31, 17, 17, 17),
    "I": (14, 4, 4, 4, 4, 4, 14),
    "J": (7, 2, 2, 2, 18, 18, 12),
    "K": (17, 18, 20, 24, 20, 18, 17),
    "L": (16, 16, 16, 16, 16, 16, 31),
    "M": (17, 27, 21, 21, 17, 17, 17),
    "N": (17, 25, 21, 19, 17, 17, 17),
    "O": (14, 17, 17, 17, 17, 17, 14),
    "P": (30, 17, 17, 30, 16, 16, 16),
    "Q": (14, 17, 17, 17, 21, 18, 13),
    "R": (30, 17, 17, 30, 20, 18, 17),
    "S": (15, 16, 16, 14, 1, 1, 30),
    "T": (31, 4, 4, 4, 4, 4, 4),
    "U": (17, 17, 17, 17, 17, 17, 14),
    "V": (17, 17, 17, 17, 17, 10, 4),
    "W": (17, 17, 17, 21, 21, 27, 17),
    "X": (17, 17, 10, 4, 10, 17, 17),
    "Y": (17, 17, 10, 4, 4, 4, 4),
    "Z": (31, 1, 2, 4, 8, 16, 31),
}


def load_timeline_jsonl(path: str | Path) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Load a `phonelab.telemetry.v1` JSONL file and optional sibling `header.json`."""
    p = Path(path)
    header: dict[str, Any] | None = None
    records: list[dict[str, Any]] = []

    if p.is_file():
        for raw in p.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("record_type") == "header":
                header = obj
            else:
                records.append(obj)

    sibling_header = p.parent / "header.json"
    if header is None and sibling_header.is_file():
        try:
            loaded = json.loads(sibling_header.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                header = loaded
        except (OSError, ValueError):
            pass

    return header, records


def _extract_record_mono_s(rec: Mapping[str, Any]) -> float | None:
    if isinstance(rec.get("monotonic_s"), (int, float)) and not isinstance(rec.get("monotonic_s"), bool):
        return float(rec["monotonic_s"])
    if isinstance(rec.get("mono_ns"), (int, float)) and not isinstance(rec.get("mono_ns"), bool):
        return float(rec["mono_ns"]) / 1e9
    return None


def _extract_record_wall_s(rec: Mapping[str, Any]) -> float | None:
    if isinstance(rec.get("timestamp"), (int, float)) and not isinstance(rec.get("timestamp"), bool):
        return float(rec["timestamp"])
    return None


def join_frame_to_timeline(
    sidecar: Mapping[str, Any],
    timeline: Sequence[Mapping[str, Any]],
    *,
    header: Mapping[str, Any] | None = None,
    max_delta_s: float = 2.0,
) -> dict[str, Any]:
    """Match a single frame sidecar to the nearest telemetry record.

    Prefers `CLOCK_MONOTONIC` (`mono_ns` / `monotonic_s`) join, falling back to
    wall `timestamp` only when monotonic timestamps are unavailable.
    """
    frame_mono_s: float | None = None
    if isinstance(sidecar.get("mono_ns"), (int, float)) and not isinstance(sidecar.get("mono_ns"), bool):
        frame_mono_s = float(sidecar["mono_ns"]) / 1e9
    elif isinstance(sidecar.get("monotonic_s"), (int, float)) and not isinstance(sidecar.get("monotonic_s"), bool):
        frame_mono_s = float(sidecar["monotonic_s"])

    frame_wall_s: float | None = None
    if isinstance(sidecar.get("timestamp"), (int, float)) and not isinstance(sidecar.get("timestamp"), bool):
        frame_wall_s = float(sidecar["timestamp"])

    matched: Mapping[str, Any] | None = None
    best_delta: float | None = None
    join_clock = "unavailable"

    if frame_mono_s is not None:
        # If header carries session_start_mono_ns and frame carries absolute mono_ns, align.
        hdr_start_ns = (header or {}).get("session_start_mono_ns")
        alt_rel_s: float | None = None
        if (
            isinstance(sidecar.get("mono_ns"), int)
            and isinstance(hdr_start_ns, int)
        ):
            alt_rel_s = (sidecar["mono_ns"] - hdr_start_ns) / 1e9

        for rec in timeline:
            rm = _extract_record_mono_s(rec)
            if rm is None:
                continue
            cand_delta = abs(rm - frame_mono_s)
            if alt_rel_s is not None:
                cand_delta = min(cand_delta, abs(rm - alt_rel_s))
            if best_delta is None or cand_delta < best_delta:
                best_delta = cand_delta
                matched = rec
        if matched is not None and best_delta is not None and best_delta <= max_delta_s:
            join_clock = "CLOCK_MONOTONIC"
        else:
            matched = None
            best_delta = None

    if matched is None and frame_wall_s is not None:
        for rec in timeline:
            rw = _extract_record_wall_s(rec)
            if rw is None:
                continue
            cand_delta = abs(rw - frame_wall_s)
            if best_delta is None or cand_delta < best_delta:
                best_delta = cand_delta
                matched = rec
        if matched is not None and best_delta is not None and best_delta <= max_delta_s:
            join_clock = "wall"
        else:
            matched = None
            best_delta = None

    clock_uncertainty_ms = sidecar.get("clock_uncertainty_ms")
    if clock_uncertainty_ms is None and matched is not None:
        clock_uncertainty_ms = matched.get("clock_uncertainty_ms")
    if clock_uncertainty_ms is None and header is not None:
        clock_uncertainty_ms = header.get("clock_uncertainty_ms")

    pkg_meta = (header or {}).get("package_metadata") or (matched or {}).get("package_metadata")

    return {
        "matched": matched is not None,
        "join_clock": join_clock,
        "join_delta_ms": round(best_delta * 1000.0, 3) if best_delta is not None else None,
        "clock_uncertainty_ms": clock_uncertainty_ms,
        "package_metadata": pkg_meta,
        "record": dict(matched) if matched is not None else None,
    }


def _frame_session_s(
    sidecar: Mapping[str, Any], joined: Mapping[str, Any], header: Mapping[str, Any] | None
) -> float | None:
    """Seconds since session start for one frame, in the same domain as marker `monotonic_s`."""
    start_ns = (header or {}).get("session_start_mono_ns")
    if isinstance(sidecar.get("mono_ns"), int) and isinstance(start_ns, int):
        return (sidecar["mono_ns"] - start_ns) / 1e9
    if joined.get("join_clock") != "wall":
        return _extract_record_mono_s(sidecar)
    rec = joined.get("record") or {}
    rec_mono, rec_wall = _extract_record_mono_s(rec), _extract_record_wall_s(rec)
    frame_wall = _extract_record_wall_s(sidecar)
    if rec_mono is None or rec_wall is None or frame_wall is None:
        return None
    return rec_mono + (frame_wall - rec_wall)


def place_fault_markers(
    frame_times_s: Sequence[float | None], timeline: Sequence[Mapping[str, Any]], *, max_delta_s: float
) -> tuple[dict[int, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Assign each timeline fault marker to the frame nearest its logcat time; returns `(by_frame, unplaced)`."""
    by_frame: dict[int, list[dict[str, Any]]] = {}
    unplaced: list[dict[str, Any]] = []
    for marker in (m for rec in timeline for m in rec.get("fault_markers") or []):
        at_s = _extract_record_mono_s({"monotonic_s": marker.get("monotonic_s")})
        nearest = min(
            ((abs(t - at_s), i) for i, t in enumerate(frame_times_s) if t is not None and at_s is not None),
            default=None,
        )
        if nearest is None or nearest[0] > max_delta_s:
            unplaced.append(dict(marker))
        else:
            by_frame.setdefault(nearest[1], []).append(dict(marker))
    return by_frame, unplaced


def format_stamp_lines(
    frame_name: str,
    sidecar: Mapping[str, Any],
    joined: Mapping[str, Any],
    fault_markers: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, str]:
    """Produce two crisp, deterministic telemetry lines for visual stamping."""
    rec = joined.get("record") or {}
    pres = rec.get("presentation") or {}
    th = rec.get("thermals") or {}
    proc = rec.get("process") or {}
    wd = rec.get("watchdog") or {}
    drv = rec.get("driver_stats") or {}

    frame_idx = sidecar.get("frame_index")
    label = f"F{frame_idx}" if isinstance(frame_idx, int) else frame_name[:12]

    if fault_markers:
        label += " FAULT=" + ",".join(dict.fromkeys(str(m.get("id")) for m in fault_markers))

    fps = pres.get("present_fps")
    p95 = pres.get("frame_time_p95_ms")
    fps_s = f"{fps:.1f}" if isinstance(fps, (int, float)) else "N/A"
    p95_s = f"{p95:.1f}MS" if isinstance(p95, (int, float)) else "N/A"
    ep = rec.get("measurement_epoch")
    ep_s = str(ep) if ep is not None else "N/A"

    unc = joined.get("clock_uncertainty_ms")
    unc_s = f"{unc:.1f}MS" if isinstance(unc, (int, float)) else "N/A"

    if not joined.get("matched"):
        line1 = f"{label} | UNAVAILABLE | UNC={unc_s}"
    else:
        line1 = f"{label} EP={ep_s} | FPS={fps_s} P95={p95_s} | UNC={unc_s}"

    soc_c = th.get("max_soc_c")
    rss_kb = proc.get("rss_kb")
    soc_s = f"{soc_c:.1f}C" if isinstance(soc_c, (int, float)) else "N/A"
    rss_s = f"{rss_kb / 1024.0:.0f}MB" if isinstance(rss_kb, (int, float)) else "N/A"

    pkg_meta = joined.get("package_metadata") or {}
    var_s = str(pkg_meta.get("variant") or "UNK").upper()[:4]
    sha_raw = pkg_meta.get("icd_sha256")
    sha_s = str(sha_raw)[:8] if isinstance(sha_raw, str) and sha_raw else "NONE"

    if wd.get("paused"):
        wd_s = "PAUSE"
    elif wd.get("armed"):
        wd_s = f"NP={wd.get('no_present_s', 'N/A')}S"
    elif wd:
        wd_s = "INIT"
    else:
        wd_s = "N/A"

    drv_s = "DRV=OK" if drv.get("status") == "available" else "DRV=N/A"
    rejected = (drv.get("dropped") or {}).get("rejected_rows")
    if rejected:
        drv_s += f" REJ={rejected}"
    line2 = f"SOC={soc_s} RSS={rss_s} WD={wd_s} | {drv_s} ICD={var_s}:{sha_s}"
    return line1.upper(), line2.upper()


# ---------------------------------------------------------------------------
# Pure-stdlib P6 PPM image helpers + crisp 5x7 bitmap font renderer
# ---------------------------------------------------------------------------


def encode_ppm(width: int, height: int, rgb_bytes: bytes) -> bytes:
    header = f"P6\n{width} {height}\n255\n".encode("ascii")
    return header + rgb_bytes


def decode_ppm(data: bytes) -> tuple[int, int, bytearray]:
    """Decode a binary P6 PPM image into `(width, height, rgb_bytearray)`."""
    tokens: list[bytes] = []
    idx = 0
    n = len(data)
    while len(tokens) < 4 and idx < n:
        while idx < n and data[idx] in b" \t\r\n":
            idx += 1
        if idx < n and data[idx] == ord("#"):
            while idx < n and data[idx] not in b"\r\n":
                idx += 1
            continue
        start = idx
        while idx < n and data[idx] not in b" \t\r\n#":
            idx += 1
        if start < idx:
            tokens.append(data[start:idx])
    if len(tokens) < 4 or tokens[0] != b"P6":
        raise ValueError("unsupported PPM format (expected P6)")
    width = int(tokens[1])
    height = int(tokens[2])
    maxval = int(tokens[3])
    if width <= 0 or height <= 0 or maxval != 255:
        raise ValueError("invalid PPM dimensions or maxval")
    # Exactly one whitespace byte separates header from binary pixel data.
    if idx < n and data[idx] in b" \t\r\n":
        idx += 1
    expected = width * height * 3
    pixels = bytearray(data[idx : idx + expected])
    if len(pixels) != expected:
        raise ValueError("truncated PPM pixel data")
    return width, height, pixels


def _draw_text_ppm(
    buf: bytearray,
    width: int,
    height: int,
    x0: int,
    y0: int,
    text: str,
    color: tuple[int, int, int],
    *,
    scale: int = 1,
) -> None:
    r, g, b = color
    cx = x0
    step = 6 * scale
    for ch in text.upper():
        glyph = _GLYPHS_5X7.get(ch, _GLYPHS_5X7["?"])
        for row_idx, bits in enumerate(glyph):
            for col_idx in range(5):
                if not (bits & (1 << (4 - col_idx))):
                    continue
                for sy in range(scale):
                    py = y0 + row_idx * scale + sy
                    if not (0 <= py < height):
                        continue
                    row_off = py * width * 3
                    for sx in range(scale):
                        px = cx + col_idx * scale + sx
                        if 0 <= px < width:
                            off = row_off + px * 3
                            buf[off] = r
                            buf[off + 1] = g
                            buf[off + 2] = b
        cx += step


def stamp_frame_bytes_ppm(
    ppm_bytes: bytes,
    line1: str,
    line2: str,
    *,
    strip_bg: tuple[int, int, int] = (18, 18, 24),
    text_fg: tuple[int, int, int] = (232, 232, 240),
    accent_fg: tuple[int, int, int] = (90, 160, 255),
) -> bytes:
    """Stamp a two-line deterministic telemetry strip below a P6 PPM frame."""
    w, h, pixels = decode_ppm(ppm_bytes)
    scale = 1 if w < 520 else 2
    pad = 4 * scale
    line_h = 9 * scale
    strip_h = pad * 2 + line_h * 2
    out_h = h + strip_h
    out = bytearray(w * out_h * 3)
    out[: len(pixels)] = pixels

    # Fill strip background deterministically.
    bg_row = bytes(strip_bg) * w
    for y in range(h, out_h):
        off = y * w * 3
        out[off : off + w * 3] = bg_row

    # 1px accent divider line.
    accent_row = bytes(accent_fg) * w
    out[h * w * 3 : (h + 1) * w * 3] = accent_row

    _draw_text_ppm(out, w, out_h, pad, h + pad, line1, text_fg, scale=scale)
    _draw_text_ppm(out, w, out_h, pad, h + pad + line_h, line2, (180, 188, 204), scale=scale)
    return encode_ppm(w, out_h, bytes(out))


def build_contact_sheet_ppm(frames_ppm: Sequence[bytes], *, cols: int = 4, gap: int = 4) -> bytes:
    """Tile stamped P6 PPM frames into a deterministic grid contact sheet."""
    if not frames_ppm:
        raise ValueError("no frames to tile")
    decoded = [decode_ppm(b) for b in frames_ppm]
    cell_w = max(w for w, _, _ in decoded)
    cell_h = max(h for _, h, _ in decoded)
    n_cols = max(1, min(int(cols), len(decoded)))
    n_rows = math.ceil(len(decoded) / n_cols)
    sheet_w = n_cols * cell_w + (n_cols + 1) * gap
    sheet_h = n_rows * cell_h + (n_rows + 1) * gap
    bg = bytes((12, 12, 16))
    sheet = bytearray(bg * (sheet_w * sheet_h))

    for idx, (fw, fh, pix) in enumerate(decoded):
        r = idx // n_cols
        c = idx % n_cols
        ox = gap + c * (cell_w + gap)
        oy = gap + r * (cell_h + gap)
        row_bytes = fw * 3
        for y in range(fh):
            src = y * row_bytes
            dst = ((oy + y) * sheet_w + ox) * 3
            sheet[dst : dst + row_bytes] = pix[src : src + row_bytes]
    return encode_ppm(sheet_w, sheet_h, bytes(sheet))


# ---------------------------------------------------------------------------
# Pillow PNG deterministic renderer
# ---------------------------------------------------------------------------


def _load_pil_font(size: int) -> Any:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - Pillow < 10.1
        return ImageFont.load_default()


def stamp_frame_bytes_png(
    raw_bytes: bytes,
    line1: str,
    line2: str,
    *,
    strip_bg: tuple[int, int, int] = (18, 18, 24),
    text_fg: tuple[int, int, int] = (232, 232, 240),
    accent_fg: tuple[int, int, int] = (90, 160, 255),
) -> bytes:
    """Stamp a two-line deterministic telemetry strip onto a frame and return PNG bytes."""
    if not _HAS_PIL:
        raise RuntimeError("Pillow is required for PNG stamping")
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    w, h = img.size
    font_size = max(11, min(18, w // 44))
    font = _load_pil_font(font_size)
    pad = max(4, font_size // 3)
    line_h = font_size + max(4, font_size // 4)
    strip_h = pad * 2 + line_h * 2

    canvas = Image.new("RGB", (w, h + strip_h), strip_bg)
    canvas.paste(img, (0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([0, h, w - 1, h], fill=accent_fg)
    draw.text((pad, h + pad), line1, fill=text_fg, font=font)
    draw.text((pad, h + pad + line_h), line2, fill=(180, 188, 204), font=font)

    out = io.BytesIO()
    canvas.save(out, format="PNG", compress_level=6, optimize=False)
    return out.getvalue()


def build_contact_sheet_png(frames_png: Sequence[bytes], *, cols: int = 4, gap: int = 4) -> bytes:
    """Tile stamped PNG frames into a deterministic grid contact sheet."""
    if not _HAS_PIL:
        raise RuntimeError("Pillow is required for PNG contact sheets")
    if not frames_png:
        raise ValueError("no frames to tile")
    images = [Image.open(io.BytesIO(b)).convert("RGB") for b in frames_png]
    cell_w = max(im.size[0] for im in images)
    cell_h = max(im.size[1] for im in images)
    n_cols = max(1, min(int(cols), len(images)))
    n_rows = math.ceil(len(images) / n_cols)
    sheet_w = n_cols * cell_w + (n_cols + 1) * gap
    sheet_h = n_rows * cell_h + (n_rows + 1) * gap
    sheet = Image.new("RGB", (sheet_w, sheet_h), (12, 12, 16))
    for idx, im in enumerate(images):
        r = idx // n_cols
        c = idx % n_cols
        sheet.paste(im, (gap + c * (cell_w + gap), gap + r * (cell_h + gap)))
    out = io.BytesIO()
    sheet.save(out, format="PNG", compress_level=6, optimize=False)
    return out.getvalue()


# ---------------------------------------------------------------------------
# Directory-level stamping workflow
# ---------------------------------------------------------------------------


def _load_sidecar_for_frame(frame_path: Path) -> dict[str, Any]:
    for cand in (
        frame_path.with_suffix(frame_path.suffix + ".json"),
        frame_path.with_suffix(".sidecar.json"),
        frame_path.with_suffix(".json"),
    ):
        if cand.is_file():
            try:
                loaded = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return loaded
            except (OSError, ValueError):
                return {}
    return {}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def stamp_frames_and_contact_sheet(
    *,
    timeline_path: str | Path,
    frames_dir: str | Path,
    out_dir: str | Path,
    header_path: str | Path | None = None,
    cols: int = 4,
    output_format: str = "auto",
    max_delta_s: float = 2.0,
) -> dict[str, Any]:
    """Join frames + sidecars to a telemetry JSONL timeline and write stamped outputs."""
    header, timeline = load_timeline_jsonl(timeline_path)
    if header_path is not None:
        hp = Path(header_path)
        if hp.is_file():
            loaded = json.loads(hp.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                header = loaded

    f_dir = Path(frames_dir)
    if not f_dir.is_dir():
        raise FileNotFoundError(f"frames directory not found: {f_dir}")

    frame_paths = sorted(
        p for p in f_dir.iterdir()
        if p.is_file() and p.suffix.lower() in _FRAME_EXTS
    )
    if not frame_paths:
        raise ValueError(f"no frame files ({', '.join(_FRAME_EXTS)}) found in {f_dir}")

    fmt = output_format.strip().lower()
    if fmt == "auto":
        fmt = "png" if _HAS_PIL else "ppm"
    if fmt not in ("png", "ppm"):
        raise ValueError(f"unsupported output format: {output_format}")
    if fmt == "png" and not _HAS_PIL:
        raise RuntimeError("Pillow is not installed; use --format ppm")

    dest = Path(out_dir)
    stamped_frames_dir = dest / "frames"
    stamped_frames_dir.mkdir(parents=True, exist_ok=True)

    stamped_blobs: list[bytes] = []
    entries: list[dict[str, Any]] = []

    sidecars = [_load_sidecar_for_frame(p) for p in frame_paths]
    joins = [join_frame_to_timeline(sc, timeline, header=header, max_delta_s=max_delta_s) for sc in sidecars]
    faults_by_frame, unplaced_faults = place_fault_markers(
        [_frame_session_s(sc, jn, header) for sc, jn in zip(sidecars, joins)], timeline, max_delta_s=max_delta_s
    )

    for idx, (fpath, sidecar, joined) in enumerate(zip(frame_paths, sidecars, joins)):
        raw = fpath.read_bytes()
        frame_faults = faults_by_frame.get(idx, [])
        line1, line2 = format_stamp_lines(fpath.name, sidecar, joined, frame_faults)
        accent = {"accent_fg": (255, 90, 90)} if frame_faults else {}

        if fmt == "png":
            stamped = stamp_frame_bytes_png(raw, line1, line2, **accent)
            out_name = f"{fpath.stem}.png"
        else:
            if not raw.startswith(b"P6"):
                raise ValueError(f"PPM backend requires P6 PPM input frame: {fpath.name}")
            stamped = stamp_frame_bytes_ppm(raw, line1, line2, **accent)
            out_name = f"{fpath.stem}.ppm"

        out_frame = stamped_frames_dir / out_name
        out_frame.write_bytes(stamped)
        stamped_blobs.append(stamped)

        entry = {
            "frame": fpath.name,
            "stamped_frame": str(out_frame.relative_to(dest)),
            "sha256": _sha256_bytes(stamped),
            "stamp_lines": [line1, line2],
            "join_clock": joined["join_clock"],
            "join_delta_ms": joined["join_delta_ms"],
            "matched": joined["matched"],
            "clock_uncertainty_ms": joined["clock_uncertainty_ms"],
            "package_metadata": joined["package_metadata"],
            "fault_markers": frame_faults,
        }
        entries.append(entry)
        out_sidecar = stamped_frames_dir / f"{out_name}.json"
        out_sidecar.write_text(json.dumps(entry, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    sheet_bytes = (
        build_contact_sheet_png(stamped_blobs, cols=cols)
        if fmt == "png"
        else build_contact_sheet_ppm(stamped_blobs, cols=cols)
    )
    sheet_path = dest / f"contact-sheet.{fmt}"
    sheet_path.write_bytes(sheet_bytes)

    manifest = {
        "schema": STAMP_MANIFEST_SCHEMA,
        "format": fmt,
        "backend": "pillow" if fmt == "png" else "stdlib-ppm",
        "cols": cols,
        "frame_count": len(entries),
        "contact_sheet": sheet_path.name,
        "contact_sheet_sha256": _sha256_bytes(sheet_bytes),
        "clock_uncertainty_ms": (header or {}).get("clock_uncertainty_ms"),
        "package_metadata": (header or {}).get("package_metadata"),
        "frames": entries,
        "unplaced_fault_markers": unplaced_faults,
    }
    manifest_path = dest / "stamp-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "manifest_path": str(manifest_path),
        "contact_sheet_path": str(sheet_path),
        **manifest,
    }
