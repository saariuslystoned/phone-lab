"""Verified video recording tests for phonelab.record."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from phonelab.adb import AdbError
from phonelab.displays import Display
from phonelab.record import handle_record_cli, record_clip, register_record_cli

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _make_mp4(dest: Path, *, black: bool = False) -> None:
    src = "color=c=black:s=320x240:d=1:r=10" if black else "testsrc=size=320x240:rate=10:duration=1"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", src,
            "-pix_fmt", "yuv420p",
            str(dest),
        ],
        check=True,
        capture_output=True,
    )


class FakeAdb:
    def __init__(self, source_mp4: Path | None = None, *, fail_shell: bool = False, fail_pull: bool = False,
                 serial: str = "REC_SECRET_SERIAL") -> None:
        self.serial = serial
        self.source_mp4 = source_mp4
        self.fail_shell = fail_shell
        self.fail_pull = fail_pull
        self.shell_calls: list[tuple[str, ...]] = []
        self.run_calls: list[list[str]] = []

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>") if self.serial else text

    def _prefix(self) -> list[str]:
        return ["adb", "-s", self.serial]

    def shell(self, *args: str, timeout: float = 15) -> str:
        self.shell_calls.append(args)
        if args and args[0] == "rm":
            return ""
        if self.fail_shell:
            raise AdbError(f"screenrecord failed on {self.serial}")
        return ""

    def _run(self, argv: list[str], timeout: float, binary: bool = False):
        self.run_calls.append(argv)
        if "pull" in argv:
            if self.fail_pull:
                return SimpleNamespace(returncode=1, stdout="", stderr=f"pull error for {self.serial}")
            dest = Path(argv[-1])
            dest.parent.mkdir(parents=True, exist_ok=True)
            assert self.source_mp4 is not None
            shutil.copyfile(self.source_mp4, dest)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg and ffprobe required")
class RecordClipTests(unittest.TestCase):
    def setUp(self) -> None:
        self.displays = [
            Display("4619827677550801152", "local:1", "Inner Display", "physical", 0, 2076, 2152, "ON", None, 160, "human", True, "inner"),
            Display("4619827677550801153", "local:2", "Outer Display", "physical", 3, 1080, 2364, "OFF", None, 159, "human", False, "cover"),
        ]

    def test_record_clip_succeeds_verifies_ffprobe_extracts_keyframe_and_cleans_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_mp4 = Path(tmp) / "src.mp4"
            _make_mp4(src_mp4, black=False)
            out_mp4 = Path(tmp) / "out" / "clip.mp4"
            adb = FakeAdb(src_mp4)
            res = record_clip(
                adb,
                duration_s=5,
                display_selector="active",
                out_path=out_mp4,
                bit_rate=2_000_000,
                size="320x240",
                displays=self.displays,
            )
            self.assertTrue(res["ok"], res.get("error"))
            self.assertEqual(res["exit_code"], 0)
            self.assertEqual(res["schema"], "phone-lab.record.v1")
            self.assertEqual((res["width"], res["height"]), (320, 240))
            self.assertGreater(res["frame_count"], 0)
            self.assertGreater(res["duration_s"], 0.0)
            self.assertTrue(out_mp4.is_file())
            self.assertTrue(Path(res["keyframe_png"]).is_file())
            self.assertTrue(res["nonblack"]["ok"])

            # Verify screenrecord command and device cleanup in finally
            rec_cmds = [c for c in adb.shell_calls if c and c[0] == "screenrecord"]
            self.assertEqual(len(rec_cmds), 1)
            self.assertIn("--time-limit", rec_cmds[0])
            self.assertIn("5", rec_cmds[0])
            self.assertIn("--display-id", rec_cmds[0])
            self.assertIn("4619827677550801152", rec_cmds[0])
            self.assertIn("--bit-rate", rec_cmds[0])
            self.assertIn("--size", rec_cmds[0])
            rm_cmds = [c for c in adb.shell_calls if c[:2] == ("rm", "-f")]
            self.assertEqual(len(rm_cmds), 1)
            self.assertEqual(rm_cmds[0][2], "/data/local/tmp/phonelab-rec-*.mp4")

            manifest = json.loads(out_mp4.with_suffix(".json").read_text())
            self.assertEqual(manifest["schema"], "phone-lab.record.v1")
            self.assertNotIn(adb.serial, json.dumps(manifest))

    def test_record_clip_always_cleans_device_on_shell_or_pull_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            adb = FakeAdb(fail_shell=True, serial="HIDDEN_SERIAL_42")
            res = record_clip(adb, duration_s=3, out_path=Path(tmp) / "fail.mp4", displays=self.displays)
            self.assertFalse(res["ok"])
            self.assertEqual(res["exit_code"], 1)
            self.assertNotIn("HIDDEN_SERIAL_42", res["error"])
            rm_cmds = [c for c in adb.shell_calls if c[:2] == ("rm", "-f")]
            self.assertEqual(len(rm_cmds), 1)

            adb_pull_fail = FakeAdb(fail_pull=True, serial="HIDDEN_SERIAL_42")
            res2 = record_clip(adb_pull_fail, duration_s=3, out_path=Path(tmp) / "fail2.mp4", displays=self.displays)
            self.assertFalse(res2["ok"])
            self.assertNotIn("HIDDEN_SERIAL_42", res2["error"])
            rm_cmds2 = [c for c in adb_pull_fail.shell_calls if c[:2] == ("rm", "-f")]
            self.assertEqual(len(rm_cmds2), 1)

    def test_record_clip_fails_on_black_video_when_assert_nonblack_true(self):
        with tempfile.TemporaryDirectory() as tmp:
            black_mp4 = Path(tmp) / "black.mp4"
            _make_mp4(black_mp4, black=True)
            out_mp4 = Path(tmp) / "out_black.mp4"
            adb = FakeAdb(black_mp4)
            res = record_clip(adb, duration_s=2, out_path=out_mp4, assert_nonblack=True, displays=self.displays)
            self.assertFalse(res["ok"])
            self.assertEqual(res["exit_code"], 1)
            self.assertIn("non-black", res["error"])

            # Same clip passes if assert_nonblack=False and extract_keyframe=False
            res_no_assert = record_clip(
                adb, duration_s=2, out_path=Path(tmp) / "out_ok.mp4",
                extract_keyframe=False, assert_nonblack=False, displays=self.displays,
            )
            self.assertTrue(res_no_assert["ok"])
            self.assertIsNone(res_no_assert["keyframe_png"])

    def test_record_clip_rejects_off_display_and_corrupt_mp4(self):
        with tempfile.TemporaryDirectory() as tmp:
            adb = FakeAdb()
            res_off = record_clip(adb, display_selector="cover", displays=self.displays)
            self.assertFalse(res_off["ok"])
            self.assertIn("OFF", res_off["error"])

            bad_mp4 = Path(tmp) / "bad.mp4"
            bad_mp4.write_bytes(b"not-a-valid-mp4-stream")
            adb_bad = FakeAdb(bad_mp4)
            res_bad = record_clip(adb_bad, out_path=Path(tmp) / "out_bad.mp4", displays=self.displays)
            self.assertFalse(res_bad["ok"])
            self.assertIn("ffprobe", res_bad["error"])

    def test_record_cli_registration_and_handler(self):
        parser = argparse.ArgumentParser(prog="phonelab")
        sub = parser.add_subparsers(dest="command", required=True)
        dev = argparse.ArgumentParser(add_help=False)
        dev.add_argument("--serial")
        register_record_cli(sub, dev)

        with tempfile.TemporaryDirectory() as tmp:
            src_mp4 = Path(tmp) / "src.mp4"
            _make_mp4(src_mp4, black=False)
            out_mp4 = Path(tmp) / "cli.mp4"
            args = parser.parse_args([
                "record", "--duration", "4", "--display", "0", "--out", str(out_mp4),
                "--bit-rate", "1500000", "--size", "320x240", "--json",
            ])
            adb = FakeAdb(src_mp4)
            from tests.test_capture import DD_TEXT, SF_TEXT
            orig_shell = adb.shell

            def shell_with_inv(*a, timeout=15):
                if a[:2] == ("dumpsys", "SurfaceFlinger"):
                    return SF_TEXT
                if a[:2] == ("dumpsys", "display"):
                    return DD_TEXT
                return orig_shell(*a, timeout=timeout)

            adb.shell = shell_with_inv
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = handle_record_cli(args, adb, Path(tmp))
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["schema"], "phone-lab.record.v1")

    def test_record_cli_handles_parent_with_json(self):
        parser = argparse.ArgumentParser(prog="phonelab")
        sub = parser.add_subparsers(dest="command", required=True)
        dev = argparse.ArgumentParser(add_help=False)
        dev.add_argument("--json", action="store_true")
        register_record_cli(sub, dev)
        args = parser.parse_args(["record", "--json"])
        self.assertTrue(args.json)
