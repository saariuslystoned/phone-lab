"""Visual proof helpers in phonelab.capture: prefix stripping, nonblack analysis, still/burst capture, CLI."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from phonelab.adb import PNG_SIGNATURE
from phonelab.capture import (
    CaptureError,
    analyze_frame_nonblack,
    capture_still,
    handle_capture_cli,
    register_capture_cli,
    strip_png_prefix,
)
from phonelab.displays import Display


def _rich_png(width: int = 240, height: int = 320) -> bytes:
    img = Image.new("RGB", (width, height), (20, 40, 60))
    draw = ImageDraw.Draw(img)
    for i in range(0, width, 8):
        draw.rectangle([i, 0, i + 7, height - 1], fill=((i * 7) % 256, (i * 13) % 256, (i * 19) % 256))
    for j in range(0, height, 16):
        draw.line([(0, j), (width - 1, j)], fill=(250, (j * 5) % 256, 30), width=2)
    draw.ellipse([16, 48, width - 16, height - 24], outline=(240, 210, 90), width=3)
    draw.line([(0, 0), (width - 1, height - 1)], fill=(90, 220, 180), width=3)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def _solid_png(width: int = 200, height: int = 200, color: tuple[int, int, int] = (0, 0, 0)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


class FakeAdb:
    def __init__(self, raw_by_sf: dict[str, bytes], serial: str = "SECRET_SER_999") -> None:
        self.serial = serial
        self.raw_by_sf = raw_by_sf
        self.exec_calls: list[tuple[str, ...]] = []

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>") if self.serial else text

    def exec_out(self, *args: str, timeout: float = 30) -> bytes:
        self.exec_calls.append(args)
        if args[:3] == ("screencap", "-p", "-d"):
            return self.raw_by_sf.get(args[3], b"")
        return b""


class StripPngPrefixTests(unittest.TestCase):
    def test_clean_png_passes_without_prefix_flag(self):
        png = _rich_png()
        cleaned, had_prefix = strip_png_prefix(png)
        self.assertFalse(had_prefix)
        self.assertEqual(cleaned, png)

    def test_strips_foldable_warning_prefix_and_trailing_bytes(self):
        png = _rich_png()
        noisy = b"[Warning] Multi-display screencap fallback\n" + png + b"\nextra"
        cleaned, had_prefix = strip_png_prefix(noisy)
        self.assertTrue(had_prefix)
        self.assertEqual(cleaned, png)

    def test_rejects_missing_signature_or_corrupt_chunks(self):
        with self.assertRaises(CaptureError):
            strip_png_prefix(b"not a png at all")
        with self.assertRaises(CaptureError):
            strip_png_prefix(PNG_SIGNATURE + b"\x00\x00\x00\x0dIHDRtruncated")
        # Valid IHDR but missing IEND
        png = _rich_png()
        without_iend = png[:-12]
        with self.assertRaises(CaptureError):
            strip_png_prefix(without_iend)


class NonblackAnalysisTests(unittest.TestCase):
    def test_black_frame_fails(self):
        res = analyze_frame_nonblack(_solid_png(color=(0, 0, 0)), min_bytes=100)
        self.assertFalse(res["ok"])
        self.assertFalse(res["nonblack"])
        self.assertGreaterEqual(len(res["reasons"]), 2)

    def test_flat_solid_nonblack_fails_std_and_colors(self):
        res = analyze_frame_nonblack(_solid_png(color=(128, 128, 128)), min_bytes=100)
        self.assertFalse(res["ok"])
        self.assertEqual(res["unique_colors"], 1)

    def test_rich_frame_passes_and_min_bytes_checked(self):
        png = _rich_png(300, 400)
        res = analyze_frame_nonblack(png, min_bytes=1000)
        self.assertTrue(res["ok"])
        self.assertEqual((res["width"], res["height"]), (300, 400))
        self.assertGreater(res["unique_colors"], 8)
        too_big_thresh = analyze_frame_nonblack(png, min_bytes=len(png) + 100)
        self.assertFalse(too_big_thresh["ok"])


class CaptureStillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.displays = [
            Display("sf_inner", "local:1", "Inner Display", "physical", 0, 240, 320, "ON", None, 40, "human", True, "inner"),
            Display("sf_cover", "local:2", "Outer Display", "physical", 3, 240, 320, "OFF", None, 40, "human", False, "cover"),
        ]

    def test_capture_auto_picks_active_strips_prefix_and_crops(self):
        png = _rich_png(240, 320)
        adb = FakeAdb({"sf_inner": b"Warning: display 3 off\n" + png})
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "shot.png"
            res = capture_still(
                adb,
                out_path=out,
                assert_nonblack=True,
                min_bytes=1000,
                crop_status_bar=True,
                displays=self.displays,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["exit_code"], 0)
            self.assertTrue(out.is_file())
            self.assertTrue(out.with_suffix(".json").is_file())
            self.assertTrue(res["frames"][0]["had_prefix"])
            self.assertEqual(res["crop_status_bar_px"], 40)
            with Image.open(out) as im:
                self.assertEqual(im.size, (240, 280))
            manifest = json.loads(out.with_suffix(".json").read_text())
            self.assertEqual(manifest["schema"], "phone-lab.capture.v1")
            self.assertEqual(manifest["display"]["sf_id"], "sf_inner")

    def test_capture_burst_writes_multiple_frames(self):
        png = _rich_png(240, 320)
        adb = FakeAdb({"sf_inner": png})
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "burst.png"
            res = capture_still(
                adb,
                display_selector="inner",
                out_path=out,
                assert_nonblack=True,
                min_bytes=1000,
                burst=3,
                interval_ms=0,
                displays=self.displays,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["frames"]), 3)
            for idx in range(1, 4):
                self.assertTrue((Path(tmp) / f"burst-{idx:03d}.png").is_file())
            self.assertTrue((Path(tmp) / "burst.json").is_file())

    def test_capture_assert_nonblack_fails_on_black_frame_and_redacts_serial(self):
        black = _solid_png(240, 320, (0, 0, 0))
        adb = FakeAdb({"sf_inner": black}, serial="MY_SECRET_SERIAL")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "MY_SECRET_SERIAL-shot.png"
            res = capture_still(
                adb,
                out_path=out,
                assert_nonblack=True,
                min_bytes=100,
                displays=self.displays,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["exit_code"], 1)
            self.assertNotIn("MY_SECRET_SERIAL", json.dumps(res))

    def test_capture_off_display_returns_error(self):
        adb = FakeAdb({})
        res = capture_still(adb, display_selector="cover", displays=self.displays)
        self.assertFalse(res["ok"])
        self.assertEqual(res["exit_code"], 1)
        self.assertIn("OFF", res["error"])

    def test_cli_registration_and_handler(self):
        parser = argparse.ArgumentParser(prog="phonelab")
        sub = parser.add_subparsers(dest="command", required=True)
        dev = argparse.ArgumentParser(add_help=False)
        dev.add_argument("--serial")
        register_capture_cli(sub, dev)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "cli.png"
            args = parser.parse_args([
                "capture", "--display", "0", "--out", str(out),
                "--assert-nonblack", "--min-bytes", "500", "--json",
            ])
            adb = FakeAdb({"sf_inner": _rich_png(240, 320)})
            # Patch inventory via displays arg? handle_capture_cli calls inventory(adb), so provide shell dumpsys
            from tests.test_capture import DD_TEXT, SF_TEXT
            adb.shell = lambda *a, timeout=15: SF_TEXT if a[:2] == ("dumpsys", "SurfaceFlinger") else DD_TEXT
            adb.raw_by_sf["4619827677550801152"] = _rich_png(240, 320)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = handle_capture_cli(args, adb, Path(tmp))
            self.assertEqual(rc, 0)
            self.assertTrue(out.is_file())
            self.assertTrue(json.loads(buf.getvalue())["ok"])

    def test_cli_registration_handles_parent_with_json(self):
        parser = argparse.ArgumentParser(prog="phonelab")
        sub = parser.add_subparsers(dest="command", required=True)
        dev = argparse.ArgumentParser(add_help=False)
        dev.add_argument("--json", action="store_true")
        register_capture_cli(sub, dev)
        args = parser.parse_args(["capture", "--json"])
        self.assertTrue(args.json)
