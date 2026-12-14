"""Phase-matched Wang et al. luminance SSIM comparison for single images and frame directories."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

try:
    import numpy as _np
except ImportError:  # pragma: no cover - optional fast path
    _np = None

SSIM_SCHEMA = "phone-lab.ssim.v1"
C1 = (0.01 * 255.0) ** 2
C2 = (0.03 * 255.0) ** 2
WINDOW_SIZE = 8
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


def _natural_key(path: Path) -> list[object]:
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", path.name)]


def parse_crop(spec: str | tuple[float, ...] | list[float] | None) -> tuple[float, float, float, float] | None:
    """Parse `--crop x,y,w,h` (pixels or normalized 0..1)."""
    if spec is None:
        return None
    if isinstance(spec, str):
        parts = [p.strip() for p in spec.split(",")]
        if len(parts) != 4:
            raise ValueError(f"crop must be x,y,w,h (got {spec!r})")
        try:
            vals = tuple(float(p) for p in parts)
        except ValueError as exc:
            raise ValueError(f"invalid numeric value in crop {spec!r}") from exc
    else:
        if len(spec) != 4:
            raise ValueError(f"crop must have 4 values (got {spec!r})")
        vals = tuple(float(v) for v in spec)

    x, y, w, h = vals
    if x < 0 or y < 0 or w <= 0 or h <= 0:
        raise ValueError(f"crop x,y must be >= 0 and w,h must be > 0 (got {vals})")
    return (x, y, w, h)


def apply_crop(img: Image.Image, crop: str | tuple[float, ...] | list[float] | None) -> Image.Image:
    """Crop a Pillow image using pixel or normalized (0..1) x,y,w,h."""
    parsed = parse_crop(crop)
    if parsed is None:
        return img
    x, y, w, h = parsed
    img_w, img_h = img.size
    if x <= 1.0 and y <= 1.0 and w <= 1.0 and h <= 1.0:
        px = int(round(x * img_w))
        py = int(round(y * img_h))
        pw = int(round(w * img_w))
        ph = int(round(h * img_h))
    else:
        px = int(round(x))
        py = int(round(y))
        pw = int(round(w))
        ph = int(round(h))

    left = max(0, min(px, img_w - 1))
    top = max(0, min(py, img_h - 1))
    right = min(img_w, left + max(1, pw))
    bottom = min(img_h, top + max(1, ph))
    if right <= left or bottom <= top:
        raise ValueError(f"crop {parsed} yields empty box on {img_w}x{img_h} image")
    return img.crop((left, top, right, bottom))


def compute_mse(img_a: Image.Image, img_b: Image.Image) -> float:
    """Mean squared error over luminance ('L') pixels."""
    if img_a.size != img_b.size:
        raise ValueError(f"image dimensions differ: {img_a.size} vs {img_b.size}")
    la = img_a if img_a.mode == "L" else img_a.convert("L")
    lb = img_b if img_b.mode == "L" else img_b.convert("L")
    diff = ImageChops.difference(la, lb)
    rms = ImageStat.Stat(diff).rms[0]
    return float(rms * rms)


def _ssim_numpy(la: Image.Image, lb: Image.Image, win: int) -> float:
    assert _np is not None
    x = _np.asarray(la, dtype=_np.float64)
    y = _np.asarray(lb, dtype=_np.float64)

    def _box_sum(arr):
        sat = _np.pad(arr, ((1, 0), (1, 0)), mode="constant", constant_values=0.0).cumsum(axis=0).cumsum(axis=1)
        return sat[win:, win:] - sat[:-win, win:] - sat[win:, :-win] + sat[:-win, :-win]

    n = float(win * win)
    inv_n = 1.0 / n
    mu_x = _box_sum(x) * inv_n
    mu_y = _box_sum(y) * inv_n
    mu_x2 = mu_x * mu_x
    mu_y2 = mu_y * mu_y
    mu_xy = mu_x * mu_y

    sigma_x2 = _np.maximum(0.0, _box_sum(x * x) * inv_n - mu_x2)
    sigma_y2 = _np.maximum(0.0, _box_sum(y * y) * inv_n - mu_y2)
    sigma_xy = _box_sum(x * y) * inv_n - mu_xy

    num = (2.0 * mu_xy + C1) * (2.0 * sigma_xy + C2)
    den = (mu_x2 + mu_y2 + C1) * (sigma_x2 + sigma_y2 + C2)
    ssim_map = num / den
    return float(_np.mean(ssim_map))


def _ssim_pure_python(la: Image.Image, lb: Image.Image, win: int) -> float:
    w, h = la.size
    px_a = la.tobytes()
    px_b = lb.tobytes()

    stride = w + 1
    zero_row = [0.0] * stride
    sat_x = [zero_row]
    sat_y = [zero_row]
    sat_xx = [zero_row]
    sat_yy = [zero_row]
    sat_xy = [zero_row]

    for r in range(h):
        off = r * w
        px, py, pxx, pyy, pxy = sat_x[r], sat_y[r], sat_xx[r], sat_yy[r], sat_xy[r]
        cx = [0.0] * stride
        cy = [0.0] * stride
        cxx = [0.0] * stride
        cyy = [0.0] * stride
        cxy = [0.0] * stride
        ax = ay = axx = ayy = axy = 0.0
        for c in range(w):
            vx = float(px_a[off + c])
            vy = float(px_b[off + c])
            ax += vx
            ay += vy
            axx += vx * vx
            ayy += vy * vy
            axy += vx * vy
            c1 = c + 1
            cx[c1] = px[c1] + ax
            cy[c1] = py[c1] + ay
            cxx[c1] = pxx[c1] + axx
            cyy[c1] = pyy[c1] + ayy
            cxy[c1] = pxy[c1] + axy
        sat_x.append(cx)
        sat_y.append(cy)
        sat_xx.append(cxx)
        sat_yy.append(cyy)
        sat_xy.append(cxy)

    inv_n = 1.0 / float(win * win)
    total = 0.0
    count = (h - win + 1) * (w - win + 1)
    for r in range(h - win + 1):
        rw = r + win
        sx0, sx1 = sat_x[r], sat_x[rw]
        sy0, sy1 = sat_y[r], sat_y[rw]
        sxx0, sxx1 = sat_xx[r], sat_xx[rw]
        syy0, syy1 = sat_yy[r], sat_yy[rw]
        sxy0, sxy1 = sat_xy[r], sat_xy[rw]
        for c in range(w - win + 1):
            cw = c + win
            sum_x = sx1[cw] - sx0[cw] - sx1[c] + sx0[c]
            sum_y = sy1[cw] - sy0[cw] - sy1[c] + sy0[c]
            sum_xx = sxx1[cw] - sxx0[cw] - sxx1[c] + sxx0[c]
            sum_yy = syy1[cw] - syy0[cw] - syy1[c] + syy0[c]
            sum_xy = sxy1[cw] - sxy0[cw] - sxy1[c] + sxy0[c]

            mu_x = sum_x * inv_n
            mu_y = sum_y * inv_n
            mu_x2 = mu_x * mu_x
            mu_y2 = mu_y * mu_y
            mu_xy = mu_x * mu_y

            sig_x2 = max(0.0, sum_xx * inv_n - mu_x2)
            sig_y2 = max(0.0, sum_yy * inv_n - mu_y2)
            sig_xy = sum_xy * inv_n - mu_xy

            num = (2.0 * mu_xy + C1) * (2.0 * sig_xy + C2)
            den = (mu_x2 + mu_y2 + C1) * (sig_x2 + sig_y2 + C2)
            total += num / den
    return total / float(count)


def compute_ssim(
    img_a: Image.Image,
    img_b: Image.Image,
    *,
    win_size: int = WINDOW_SIZE,
    use_numpy: bool = True,
) -> float:
    """Compute Wang et al. luminance SSIM with an 8x8 local box window via integral image."""
    if img_a.size != img_b.size:
        raise ValueError(f"image dimensions differ: {img_a.size} vs {img_b.size}")
    w, h = img_a.size
    if w <= 0 or h <= 0:
        raise ValueError("empty image")
    win = max(1, min(int(win_size), w, h))
    la = img_a if img_a.mode == "L" else img_a.convert("L")
    lb = img_b if img_b.mode == "L" else img_b.convert("L")
    if use_numpy and _np is not None:
        return _ssim_numpy(la, lb, win)
    return _ssim_pure_python(la, lb, win)


def _load_luma(path: Path, crop: tuple[float, float, float, float] | None) -> Image.Image:
    with Image.open(path) as img:
        cropped = apply_crop(img, crop) if crop is not None else img
        return cropped.convert("L")


def compare_images(
    path_a: str | Path,
    path_b: str | Path,
    *,
    crop: str | tuple[float, ...] | list[float] | None = None,
    min_ssim: float = 0.95,
) -> dict:
    """Compare two image files and return SSIM metrics and pass/fail exit code."""
    pa, pb = Path(path_a), Path(path_b)
    parsed_crop = parse_crop(crop)
    la = _load_luma(pa, parsed_crop)
    lb = _load_luma(pb, parsed_crop)
    score = compute_ssim(la, lb)
    mse = compute_mse(la, lb)
    passed = score >= float(min_ssim)
    return {
        "schema": SSIM_SCHEMA,
        "mode": "pair",
        "ok": passed,
        "passed": passed,
        "path_a": str(pa),
        "path_b": str(pb),
        "crop": list(parsed_crop) if parsed_crop is not None else None,
        "width": la.size[0],
        "height": la.size[1],
        "ssim": round(score, 6),
        "mse": round(mse, 6),
        "min_ssim": float(min_ssim),
        "exit_code": 0 if passed else 4,
    }


def _list_images(directory: Path) -> list[Path]:
    files = [p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
    files.sort(key=_natural_key)
    return files


def compare_directories(
    dir_a: str | Path,
    dir_b: str | Path,
    *,
    crop: str | tuple[float, ...] | list[float] | None = None,
    min_ssim: float = 0.95,
    max_shift: int = 5,
) -> dict:
    """Compare two frame directories with MSE phase-shift alignment and per-pair SSIM."""
    da, db = Path(dir_a), Path(dir_b)
    parsed_crop = parse_crop(crop)
    files_a = _list_images(da)
    files_b = _list_images(db)
    if not files_a or not files_b:
        raise ValueError(f"both directories must contain images (got {len(files_a)} and {len(files_b)})")

    imgs_a = [_load_luma(p, parsed_crop) for p in files_a]
    imgs_b = [_load_luma(p, parsed_crop) for p in files_b]
    shift_lim = max(0, int(max_shift))

    best_shift: int | None = None
    best_mse: float | None = None
    for shift in range(-shift_lim, shift_lim + 1):
        mses: list[float] = []
        for idx_a, img_a in enumerate(imgs_a):
            idx_b = idx_a + shift
            if 0 <= idx_b < len(imgs_b):
                mses.append(compute_mse(img_a, imgs_b[idx_b]))
        if not mses:
            continue
        avg_mse = sum(mses) / len(mses)
        if best_mse is None or avg_mse < best_mse - 1e-12 or (
            abs(avg_mse - best_mse) <= 1e-12
            and best_shift is not None
            and (abs(shift), 0 if shift >= 0 else 1) < (abs(best_shift), 0 if best_shift >= 0 else 1)
        ):
            best_mse = avg_mse
            best_shift = shift

    if best_shift is None:
        raise ValueError("no overlapping frame pairs found for the given --max-shift")

    pairs: list[dict] = []
    for idx_a, img_a in enumerate(imgs_a):
        idx_b = idx_a + best_shift
        if 0 <= idx_b < len(imgs_b):
            img_b = imgs_b[idx_b]
            score = compute_ssim(img_a, img_b)
            mse = compute_mse(img_a, img_b)
            pairs.append({
                "index_a": idx_a,
                "index_b": idx_b,
                "a": files_a[idx_a].name,
                "b": files_b[idx_b].name,
                "ssim": round(score, 6),
                "mse": round(mse, 6),
            })

    scores = [p["ssim"] for p in pairs]
    min_obs = min(scores)
    mean_obs = sum(scores) / len(scores)
    max_obs = max(scores)
    passed = min_obs >= float(min_ssim)

    return {
        "schema": SSIM_SCHEMA,
        "mode": "directory",
        "ok": passed,
        "passed": passed,
        "dir_a": str(da),
        "dir_b": str(db),
        "crop": list(parsed_crop) if parsed_crop is not None else None,
        "max_shift": shift_lim,
        "shift": best_shift,
        "mean_mse": round(best_mse if best_mse is not None else 0.0, 6),
        "pair_count": len(pairs),
        "min_ssim_observed": round(min_obs, 6),
        "mean_ssim": round(mean_obs, 6),
        "max_ssim": round(max_obs, 6),
        "min_ssim": float(min_ssim),
        "pairs": pairs,
        "exit_code": 0 if passed else 4,
    }


def compare_paths(
    path_a: str | Path,
    path_b: str | Path,
    *,
    crop: str | tuple[float, ...] | list[float] | None = None,
    min_ssim: float = 0.95,
    max_shift: int = 5,
) -> dict:
    """Compare two files or two frame directories."""
    pa, pb = Path(path_a), Path(path_b)
    if not pa.exists():
        raise ValueError(f"path does not exist: {pa}")
    if not pb.exists():
        raise ValueError(f"path does not exist: {pb}")
    if pa.is_dir() and pb.is_dir():
        return compare_directories(pa, pb, crop=crop, min_ssim=min_ssim, max_shift=max_shift)
    if pa.is_file() and pb.is_file():
        return compare_images(pa, pb, crop=crop, min_ssim=min_ssim)
    raise ValueError("pathA and pathB must both be files or both be directories")


def register_ssim_cli(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register the offline `ssim` subcommand and return its parser."""
    p = subparsers.add_parser(
        "ssim",
        help="compare two images or frame directories using phase-matched luminance SSIM",
    )
    p.add_argument("pathA", help="first image file or frame directory")
    p.add_argument("pathB", help="second image file or frame directory")
    p.add_argument("--crop", default=None, help="crop region x,y,w,h (pixels or normalized 0..1)")
    p.add_argument("--min-ssim", type=float, default=0.95, help="minimum passing SSIM threshold (default 0.95)")
    p.add_argument("--max-shift", type=int, default=5, help="max frame shift for directory alignment (default 5)")
    p.add_argument("--json", action="store_true", help="print result JSON to stdout")
    return p


def handle_ssim_cli(args: argparse.Namespace) -> int:
    """Execute `phonelab ssim` and return 0 on pass, 4 below --min-ssim, 2 on bad inputs."""
    try:
        result = compare_paths(
            args.pathA,
            args.pathB,
            crop=args.crop,
            min_ssim=args.min_ssim,
            max_shift=args.max_shift,
        )
    except ValueError as exc:
        if args.json:
            print(json.dumps({"schema": SSIM_SCHEMA, "ok": False, "error": str(exc), "exit_code": 2}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2))
    elif result["mode"] == "pair":
        status = "PASS" if result["passed"] else "FAIL"
        print(f"{status} ssim={result['ssim']:.4f} (min={result['min_ssim']:.4f}) mse={result['mse']:.2f}")
    else:
        status = "PASS" if result["passed"] else "FAIL"
        print(
            f"{status} shift={result['shift']} pairs={result['pair_count']} "
            f"min_ssim={result['min_ssim_observed']:.4f} mean_ssim={result['mean_ssim']:.4f} "
            f"(min={result['min_ssim']:.4f})"
        )
    return int(result["exit_code"])
