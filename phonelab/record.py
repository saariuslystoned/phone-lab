"""Verified Android screen recording via `screenrecord`, `ffprobe`, and `ffmpeg`."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import displays as display_model
from .adb import Adb, AdbError
from .capture import CaptureError, analyze_frame_nonblack
from .displays import Display

RECORD_SCHEMA = "phone-lab.record.v1"


class RecordError(Exception):
    """Screen recording or verification failed."""


def _probe_video(local_mp4: Path, ffprobe: str = "ffprobe") -> dict:
    """Verify MP4 has a valid non-empty video stream using ffprobe."""
    argv = [
        ffprobe,
        "-v", "error",
        "-select_streams", "v:0",
        "-count_frames",
        "-show_entries", "stream=codec_name,width,height,nb_read_frames,nb_frames,duration",
        "-show_entries", "format=duration,size",
        "-of", "json",
        str(local_mp4),
    ]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except OSError as exc:
        raise RecordError(f"could not run {ffprobe}: {exc}") from None
    except subprocess.TimeoutExpired:
        raise RecordError(f"{ffprobe} timed out inspecting {local_mp4.name}") from None

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:240]
        raise RecordError(f"ffprobe failed (exit {proc.returncode}): {detail}")

    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RecordError(f"ffprobe returned invalid JSON: {exc}") from None

    streams = data.get("streams") or []
    if not streams:
        raise RecordError("ffprobe found no video stream")
    stream = streams[0]
    fmt = data.get("format") or {}

    width = int(stream.get("width") or 0)
    height = int(stream.get("height") or 0)
    raw_frames = stream.get("nb_read_frames") or stream.get("nb_frames") or 0
    try:
        frame_count = int(raw_frames)
    except (TypeError, ValueError):
        frame_count = 0

    raw_dur = stream.get("duration") or fmt.get("duration") or 0
    try:
        duration = float(raw_dur)
    except (TypeError, ValueError):
        duration = 0.0

    if width <= 0 or height <= 0:
        raise RecordError(f"invalid video dimensions: {width}x{height}")
    if frame_count <= 0:
        raise RecordError(f"video has no frames (frame_count={frame_count})")
    if duration <= 0.0:
        raise RecordError(f"video has non-positive duration ({duration})")

    return {
        "codec": stream.get("codec_name"),
        "width": width,
        "height": height,
        "frame_count": frame_count,
        "duration_s": round(duration, 4),
    }


def _extract_keyframe(local_mp4: Path, keyframe_path: Path | None, ffmpeg: str = "ffmpeg") -> bytes:
    """Extract the first video frame as PNG bytes (and write to `keyframe_path` if given)."""
    if keyframe_path is not None:
        keyframe_path.parent.mkdir(parents=True, exist_ok=True)
        argv = [ffmpeg, "-y", "-v", "error", "-i", str(local_mp4), "-frames:v", "1", str(keyframe_path)]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        except OSError as exc:
            raise RecordError(f"could not run {ffmpeg}: {exc}") from None
        except subprocess.TimeoutExpired:
            raise RecordError(f"{ffmpeg} timed out extracting keyframe") from None
        if proc.returncode != 0 or not keyframe_path.is_file():
            detail = (proc.stderr or proc.stdout or "").strip()[:240]
            raise RecordError(f"ffmpeg keyframe extraction failed: {detail}")
        return keyframe_path.read_bytes()

    argv = [
        ffmpeg, "-v", "error", "-i", str(local_mp4),
        "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-",
    ]
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=30)
    except OSError as exc:
        raise RecordError(f"could not run {ffmpeg}: {exc}") from None
    except subprocess.TimeoutExpired:
        raise RecordError(f"{ffmpeg} timed out extracting keyframe") from None
    if proc.returncode != 0 or not proc.stdout:
        detail = (proc.stderr or b"").decode(errors="replace").strip()[:240]
        raise RecordError(f"ffmpeg keyframe pipe failed: {detail}")
    return proc.stdout


def _default_mp4_path(out_path: str | Path | None, device_dir: Path | None, display: Display) -> Path:
    if out_path is not None:
        return Path(out_path)
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
    panel_tag = display.panel_role or display.role or "display"
    root = (Path(device_dir) / "recordings") if device_dir else Path("recordings")
    return root / f"clip-{panel_tag}-{stamp}.mp4"


def record_clip(
    adb: Adb,
    *,
    duration_s: int = 15,
    display_selector: str | int | None = None,
    out_path: str | Path | None = None,
    bit_rate: int | None = None,
    size: str | None = None,
    extract_keyframe: bool = True,
    assert_nonblack: bool = True,
    device_dir: Path | None = None,
    displays: list[Display] | None = None,
    min_bytes: int = 10_000,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
) -> dict:
    """Record a screenrecord MP4 clip on a resolved display, pull, probe, extract keyframe, and clean up device temp files."""
    redact = getattr(adb, "redact", lambda s: s)
    dur = int(duration_s)
    if dur <= 0:
        return {"ok": False, "schema": RECORD_SCHEMA, "error": "duration_s must be > 0", "exit_code": 1}

    try:
        all_displays = displays if displays is not None else display_model.inventory(adb)
        display = display_model.resolve_display(all_displays, display_selector)
    except (AdbError, ValueError) as exc:
        return {"ok": False, "schema": RECORD_SCHEMA, "error": redact(str(exc)), "exit_code": 1}

    if display.state == "OFF":
        return {
            "ok": False,
            "schema": RECORD_SCHEMA,
            "error": redact(f"display {display.name!r} (logical {display.logical_id}) is OFF"),
            "display": display_model.to_json(display),
            "exit_code": 1,
        }

    local_mp4 = _default_mp4_path(out_path, device_dir, display)
    local_mp4.parent.mkdir(parents=True, exist_ok=True)
    manifest_path = local_mp4.with_suffix(".json")
    keyframe_path = local_mp4.with_name(f"{local_mp4.stem}-keyframe.png") if extract_keyframe else None

    rec_id = f"{int(time.time() * 1000)}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    remote_path = f"/data/local/tmp/phonelab-rec-{rec_id}.mp4"

    cmd = ["screenrecord", "--time-limit", str(dur)]
    if display.sf_id:
        cmd.extend(["--display-id", str(display.sf_id)])
    if bit_rate is not None:
        cmd.extend(["--bit-rate", str(int(bit_rate))])
    if size is not None:
        cmd.extend(["--size", str(size)])
    cmd.append(remote_path)

    error_msg: str | None = None
    probe_info: dict | None = None
    nonblack_info: dict | None = None
    mp4_sha256: str | None = None
    mp4_bytes: int = 0

    try:
        adb.shell(*cmd, timeout=max(30.0, float(dur) + 30.0))
        pull_res = adb._run(adb._prefix() + ["pull", remote_path, str(local_mp4)], timeout=60)
        if pull_res.returncode != 0:
            detail = (getattr(pull_res, "stderr", "") or getattr(pull_res, "stdout", "") or "").strip()[:200]
            raise RecordError(f"adb pull failed (exit {pull_res.returncode}): {detail}")
    except (AdbError, RecordError) as exc:
        error_msg = redact(str(exc))
    finally:
        try:
            adb.shell("rm", "-f", "/data/local/tmp/phonelab-rec-*.mp4", timeout=10)
        except Exception:
            pass

    if error_msg is None:
        if not local_mp4.is_file() or local_mp4.stat().st_size == 0:
            error_msg = redact(f"pulled MP4 is missing or empty: {local_mp4}")
        else:
            raw_mp4 = local_mp4.read_bytes()
            mp4_bytes = len(raw_mp4)
            mp4_sha256 = hashlib.sha256(raw_mp4).hexdigest()
            try:
                probe_info = _probe_video(local_mp4, ffprobe=ffprobe)
                if extract_keyframe or assert_nonblack:
                    kf_png = _extract_keyframe(local_mp4, keyframe_path, ffmpeg=ffmpeg)
                    nonblack_info = analyze_frame_nonblack(kf_png, min_bytes=min_bytes)
                    if assert_nonblack and not nonblack_info["ok"]:
                        error_msg = redact("keyframe failed non-black check: " + "; ".join(nonblack_info["reasons"]))
            except (RecordError, CaptureError) as exc:
                error_msg = redact(str(exc))

    ok = error_msg is None
    result = {
        "schema": RECORD_SCHEMA,
        "ok": ok,
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "display": display_model.to_json(display),
        "requested_duration_s": dur,
        "mp4": redact(str(local_mp4)),
        "mp4_bytes": mp4_bytes,
        "mp4_sha256": mp4_sha256,
        "codec": probe_info["codec"] if probe_info else None,
        "width": probe_info["width"] if probe_info else None,
        "height": probe_info["height"] if probe_info else None,
        "frame_count": probe_info["frame_count"] if probe_info else None,
        "duration_s": probe_info["duration_s"] if probe_info else None,
        "keyframe_png": redact(str(keyframe_path)) if (keyframe_path and keyframe_path.is_file()) else None,
        "nonblack": nonblack_info,
        "manifest_path": redact(str(manifest_path)),
        "exit_code": 0 if ok else 1,
    }
    if error_msg is not None:
        result["error"] = redact(error_msg)

    manifest_path.write_text(redact(json.dumps(result, indent=2)))
    return result


def register_record_cli(subparsers: argparse._SubParsersAction, device_parent: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Register the `record` subcommand and return its parser."""
    rec = subparsers.add_parser(
        "record",
        help="record a verified screenrecord MP4 clip from a display",
        parents=[device_parent],
    )
    rec.add_argument("--duration", type=int, default=15, help="recording duration in seconds (default 15)")
    rec.add_argument("--display", default=None, help="display selector: active, inner, cover, agent, logical id, or sf_id")
    rec.add_argument("--out", default=None, help="output MP4 path")
    rec.add_argument("--bit-rate", type=int, default=None, help="screenrecord --bit-rate in bps")
    rec.add_argument("--size", default=None, help="screenrecord --size WIDTHxHEIGHT")
    rec.add_argument("--no-keyframe", action="store_true", help="skip writing keyframe PNG")
    rec.add_argument("--no-assert-nonblack", action="store_true", help="do not fail when keyframe looks black/blank")
    if "--json" not in rec._option_string_actions:
        rec.add_argument("--json", action="store_true", help="print result JSON to stdout")
    if "--runs-dir" not in rec._option_string_actions:
        rec.add_argument("--runs-dir", default="runs/phone-lab-runs")
    if "--device-tag" not in rec._option_string_actions:
        rec.add_argument("--device-tag", help="override the device tag (derived from model by default)")
    return rec


def handle_record_cli(args: argparse.Namespace, adb: Adb, device_dir: Path) -> int:
    """Execute `phonelab record` and return the process exit code."""
    redact = getattr(adb, "redact", lambda s: s)
    result = record_clip(
        adb,
        duration_s=args.duration,
        display_selector=args.display,
        out_path=args.out,
        bit_rate=args.bit_rate,
        size=args.size,
        extract_keyframe=not args.no_keyframe,
        assert_nonblack=not args.no_assert_nonblack,
        device_dir=device_dir,
    )
    if args.json:
        print(redact(json.dumps(result, indent=2)))
    elif result.get("ok"):
        print(redact(
            f"{result['mp4']} ({result['width']}x{result['height']}, "
            f"{result['frame_count']} frames, {result['duration_s']}s)"
        ))
    else:
        print(redact(f"error: {result.get('error', 'record failed')}"), file=sys.stderr)
    return int(result.get("exit_code", 0 if result.get("ok") else 1))
