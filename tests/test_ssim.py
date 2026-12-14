"""Phase-matched luminance SSIM tests for phonelab.ssim."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from phonelab.ssim import (
    apply_crop,
    compare_directories,
    compare_images,
    compute_ssim,
    handle_ssim_cli,
    parse_crop,
    register_ssim_cli,
)


def _pattern(seed: int, width: int = 64, height: int = 64, *, badge: tuple[int, int, int] | None = None) -> Image.Image:
    img = Image.new("RGB", (width, height), (30, 50, 70))
    draw = ImageDraw.Draw(img)
    for x in range(0, width, 8):
        val = ((x + seed * 11) * 7) % 256
        draw.rectangle([x, 0, x + 7, height - 1], fill=(val, (val + 60) % 256, (val + 120) % 256))
    draw.rectangle([8 + (seed * 5) % 24, 16, 28 + (seed * 5) % 24, 48], fill=(240, 200, 40))
    if badge is not None:
        draw.rectangle([0, 0, 12, 12], fill=badge)
    return img


class SsimCoreTests(unittest.TestCase):
    def test_identical_images_return_one_and_pure_python_matches_numpy(self):
        img = _pattern(1, 64, 64)
        s_np = compute_ssim(img, img, use_numpy=True)
        s_py = compute_ssim(img, img, use_numpy=False)
        self.assertAlmostEqual(s_np, 1.0, places=9)
        self.assertAlmostEqual(s_py, 1.0, places=9)

        # Also test on slightly perturbed images
        img2 = _pattern(2, 64, 64)
        s2_np = compute_ssim(img, img2, use_numpy=True)
        s2_py = compute_ssim(img, img2, use_numpy=False)
        self.assertAlmostEqual(s2_np, s2_py, places=9)
        self.assertLess(s2_np, 0.95)

    def test_uniform_images_do_not_divide_by_zero(self):
        black = Image.new("L", (32, 32), 0)
        white = Image.new("L", (32, 32), 255)
        self.assertAlmostEqual(compute_ssim(black, black, use_numpy=False), 1.0, places=9)
        self.assertLess(compute_ssim(black, white, use_numpy=False), 0.01)

    def test_pixel_and_normalized_crop(self):
        img_a = _pattern(1, 80, 80, badge=(255, 0, 0))
        img_b = _pattern(1, 80, 80, badge=(0, 255, 0))  # differs only in top-left 13x13 badge
        # Full image differs
        self.assertLess(compute_ssim(img_a, img_b), 0.99)
        # Cropping away the top quarter makes them identical (both pixel & normalized)
        crop_px = apply_crop(img_a, "0,20,80,60")
        crop_px_b = apply_crop(img_b, "0,20,80,60")
        self.assertAlmostEqual(compute_ssim(crop_px, crop_px_b), 1.0, places=9)

        crop_norm_a = apply_crop(img_a, "0.0,0.25,1.0,0.75")
        crop_norm_b = apply_crop(img_b, "0.0,0.25,1.0,0.75")
        self.assertEqual(crop_norm_a.size, (80, 60))
        self.assertAlmostEqual(compute_ssim(crop_norm_a, crop_norm_b), 1.0, places=9)

    def test_invalid_crop_raises(self):
        with self.assertRaises(ValueError):
            parse_crop("1,2,3")
        with self.assertRaises(ValueError):
            parse_crop("0,0,0,10")


class SsimDirectoryAndCliTests(unittest.TestCase):
    def test_directory_phase_alignment_recovers_shift(self):
        with tempfile.TemporaryDirectory() as tmp:
            dir_a = Path(tmp) / "a"
            dir_b = Path(tmp) / "b"
            dir_a.mkdir()
            dir_b.mkdir()

            frames = [_pattern(i, 64, 64) for i in range(6)]
            # dir_a has frames 0..4, dir_b starts 2 frames later (frames 2..5 + extra)
            for idx in range(5):
                frames[idx].save(dir_a / f"frame_{idx + 1}.png")
            for idx, frame in enumerate([frames[2], frames[3], frames[4], frames[5]]):
                frame.save(dir_b / f"frame_{idx + 1}.png")

            # Wait: dir_a[2] == frames[2] == dir_b[0], so idx_b = idx_a + (-2) -> shift = -2
            res = compare_directories(dir_a, dir_b, min_ssim=0.95, max_shift=4)
            self.assertTrue(res["passed"], res)
            self.assertEqual(res["shift"], -2)
            self.assertEqual(res["pair_count"], 3)
            self.assertAlmostEqual(res["min_ssim_observed"], 1.0, places=6)
            self.assertEqual(res["exit_code"], 0)

    def test_cli_exit_codes_0_and_4_and_2(self):
        parser = argparse.ArgumentParser(prog="phonelab")
        sub = parser.add_subparsers(dest="command", required=True)
        register_ssim_cli(sub)

        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "a.png"
            p2 = Path(tmp) / "b.png"
            p3 = Path(tmp) / "c.png"
            _pattern(1, 64, 64).save(p1)
            _pattern(1, 64, 64).save(p2)
            _pattern(3, 64, 64).save(p3)

            # Pass -> exit 0
            args_ok = parser.parse_args(["ssim", str(p1), str(p2), "--json"])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_ok = handle_ssim_cli(args_ok)
            self.assertEqual(rc_ok, 0)
            self.assertTrue(json.loads(buf.getvalue())["passed"])

            # Below min_ssim -> exit 4
            args_fail = parser.parse_args(["ssim", str(p1), str(p3), "--min-ssim", "0.95", "--json"])
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc_fail = handle_ssim_cli(args_fail)
            self.assertEqual(rc_fail, 4)
            payload = json.loads(buf2.getvalue())
            self.assertFalse(payload["passed"])
            self.assertEqual(payload["exit_code"], 4)

            # Missing path -> exit 2
            args_bad = parser.parse_args(["ssim", str(p1), str(Path(tmp) / "missing.png"), "--json"])
            buf3 = io.StringIO()
            with contextlib.redirect_stdout(buf3):
                rc_bad = handle_ssim_cli(args_bad)
            self.assertEqual(rc_bad, 2)
