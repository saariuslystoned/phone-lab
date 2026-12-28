"""Offline unit and CLI tests for D8-GAP-2:
- Fast container/packet-header `ffprobe` video probing with scaled timeouts (`phonelab.record`)
- Opt-in read-only personal-device focus/call/notification-shade guard (`phonelab.capture`, `phonelab.record`)
- Closed 8-class failure taxonomy, bounded retry policies, and receipt validation (`phonelab.handoff`, `phonelab.receipts`)
- CLI `--focus-guard` / `--allowed-package` wiring preserving exit 20 and 48-command parity.
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image, ImageDraw

from phonelab.__main__ import build_parser, main as cli_main
from phonelab.adb import AdbError
from phonelab.capture import (
    FOREGROUND_GUARD_SCHEMA,
    INTERRUPTION_ACTIVE_CALL,
    INTERRUPTION_NON_ALLOWED_FOREGROUND,
    INTERRUPTION_NOTIFICATION_SHADE,
    INTERRUPTION_PROBE_UNAVAILABLE,
    assert_foreground_uninterrupted,
    capture_still,
    observe_foreground_guard,
)
from phonelab.displays import Display
from phonelab.handoff import (
    FAILURE_APP_EXIT,
    FAILURE_BOOT_READINESS,
    FAILURE_CAPTURE_FAILURE,
    FAILURE_CLASSES,
    FAILURE_HARNESS_CONFIG_ERROR,
    FAILURE_OUTCOME_SCHEMA,
    FAILURE_OWNER_INTERRUPTION,
    FAILURE_RETRY_POLICIES,
    FAILURE_SUSPECTED_DRIVER_FAULT,
    FAILURE_THERMAL_STOP,
    FAILURE_TRANSPORT_LOSS,
    HANDOFF_SCHEMA,
    OWNER_HANDOFF_EXIT_CODE,
    WAIT_UNLOCK,
    WAIT_USB_REPLUG,
    OwnerHandoff,
    RetryPolicy,
    classify_failure_outcome,
    classify_owner_handoff,
    get_failure_retry_policy,
    validate_failure_outcome,
)
from phonelab.receipts import (
    RECEIPT_SCHEMA,
    build_session_receipt,
    format_session_summary,
    validate_session_receipt,
)
from phonelab.record import (
    PROBE_TIMEOUT_CAP_S,
    PROBE_TIMEOUT_FLOOR_S,
    RecordError,
    _probe_timeout_s,
    _probe_video,
    record_clip,
    record_screen,
)
from phonelab.registry import build_describe_payload, verify_typed_spec_parity
from tests.test_capture import DD_TEXT, SF_TEXT


def _synth_host_path(user: str = "operator", tail: str = "tmp/out.json") -> str:
    return "/" + "Users" + "/" + user + "/" + tail


def _rich_png(width: int = 240, height: int = 320) -> bytes:
    img = Image.new("RGB", (width, height), (24, 48, 72))
    draw = ImageDraw.Draw(img)
    for i in range(0, width, 8):
        draw.rectangle([i, 0, i + 7, height - 1], fill=((i * 7) % 256, (i * 13) % 256, (i * 19) % 256))
    for j in range(0, height, 16):
        draw.line([(0, j), (width - 1, j)], fill=(250, (j * 5) % 256, 30), width=2)
    draw.ellipse([16, 48, width - 16, height - 24], outline=(240, 210, 90), width=3)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def _win_displays(focus: str, focused_app: str = "com.example.target/.MainActivity", extra: str = "") -> str:
    lines = [
        "WINDOW MANAGER DISPLAY CONTENTS (dumpsys window displays)",
        "  Display: mDisplayId=0",
        f"    mCurrentFocus={focus}",
        f"    mFocusedApp=ActivityRecord{{aa11 u0 {focused_app} t12}}",
    ]
    if extra:
        lines.append(f"    {extra}")
    return "\n".join(lines) + "\n"


def _activity_dump(pkg: str = "com.example.target") -> str:
    return (
        "ACTIVITY MANAGER ACTIVITIES (dumpsys activity activities)\n"
        f"  topResumedActivity=ActivityRecord{{bb22 u0 {pkg}/.MainActivity t12}}\n"
    )


def _telephony_dump(call_state: str = "0", *, extra_phone_state: str | None = None, local_logs: str = "") -> str:
    lines = [
        "last known state:",
        "  Phone Id=0",
        f"    mCallState={call_state}",
        "    mForegroundCallState=0",
    ]
    if extra_phone_state is not None:
        lines.extend(["  Phone Id=1", f"    mCallState={extra_phone_state}"])
    if local_logs:
        lines.extend(["Local logs:", local_logs])
    return "\n".join(lines) + "\n"


class _GuardFakeAdb:
    def __init__(
        self,
        *,
        window_displays: str | list[str] | Exception = "",
        window_windows: str = "",
        activity: str | list[str] | Exception = "",
        telephony: str | list[str] | Exception = "",
        png_bytes: bytes | None = None,
        mp4_bytes: bytes = b"fake-mp4-data" * 1024,
        serial: str = "SYNTH_TEST_GUARD_01",
        tag: str = "synth-personal",
    ) -> None:
        self.serial = serial
        self.tag = tag
        self.lock_key = tag
        self.model = "Synth Test Phone"
        self.window_displays = window_displays
        self.window_windows = window_windows
        self.activity = activity
        self.telephony = telephony
        self.png_bytes = png_bytes if png_bytes is not None else _rich_png()
        self.mp4_bytes = mp4_bytes
        self.shell_calls: list[tuple[str, ...]] = []
        self.exec_calls: list[tuple[str, ...]] = []
        self.run_calls: list[list[str]] = []
        self._counts = {"window": 0, "activity": 0, "telephony": 0}

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>") if self.serial else text

    def _prefix(self) -> list[str]:
        return ["adb", "-s", self.serial]

    def _next(self, key: str, source: str | list[str] | Exception) -> str:
        if isinstance(source, Exception):
            raise source
        if isinstance(source, list):
            idx = self._counts[key]
            self._counts[key] += 1
            item = source[min(idx, len(source) - 1)]
            if isinstance(item, Exception):
                raise item
            return item
        return source

    def shell(self, *args: str, timeout: float = 15) -> str:
        self.shell_calls.append(args)
        if args[:2] == ("dumpsys", "SurfaceFlinger"):
            return SF_TEXT
        if args[:2] == ("dumpsys", "display"):
            return DD_TEXT
        if args[:3] == ("dumpsys", "window", "displays"):
            return self._next("window", self.window_displays)
        if args[:3] == ("dumpsys", "window", "windows"):
            return self.window_windows
        if args[:3] == ("dumpsys", "activity", "activities"):
            return self._next("activity", self.activity)
        if args[:2] == ("dumpsys", "telephony.registry"):
            return self._next("telephony", self.telephony)
        if args and args[0] in ("screenrecord", "rm"):
            return ""
        return ""

    def exec_out(self, *args: str, timeout: float = 30) -> bytes:
        self.exec_calls.append(args)
        if args[:3] == ("screencap", "-p", "-d"):
            return self.png_bytes
        return b""

    def _run(self, argv: list[str], timeout: float, binary: bool = False):
        self.run_calls.append(argv)
        if "pull" in argv:
            dest = Path(argv[-1])
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(self.mp4_bytes)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class RecordProbeTimeoutAndFallbackTests(unittest.TestCase):
    def test_probe_video_uses_fast_container_nb_frames_without_count_frames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "fast.mp4"
            mp4.write_bytes(b"\x00" * 4096)
            seen_calls: list[tuple[list[str], float]] = []

            def fake_run(argv, capture_output=True, text=True, timeout=None):
                seen_calls.append((list(argv), float(timeout)))
                payload = {
                    "streams": [
                        {
                            "codec_name": "h264",
                            "width": 1080,
                            "height": 2400,
                            "nb_frames": "1800",
                            "duration": "30.000000",
                        }
                    ],
                    "format": {"duration": "30.000000", "size": "4096"},
                }
                return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

            with mock.patch("phonelab.record.subprocess.run", side_effect=fake_run):
                info = _probe_video(mp4, expected_duration_s=30)

            self.assertEqual(len(seen_calls), 1)
            argv, used_timeout = seen_calls[0]
            self.assertNotIn("-count_frames", argv)
            self.assertNotIn("-count_packets", argv)
            self.assertGreaterEqual(used_timeout, PROBE_TIMEOUT_FLOOR_S)
            self.assertEqual(
                info,
                {
                    "codec": "h264",
                    "width": 1080,
                    "height": 2400,
                    "frame_count": 1800,
                    "duration_s": 30.0,
                    "frame_count_source": "container_nb_frames",
                },
            )

    def test_probe_video_falls_back_to_count_packets_never_count_frames(self) -> None:
        for missing_val in (None, "N/A", "0", ""):
            with self.subTest(nb_frames=missing_val), tempfile.TemporaryDirectory() as tmp:
                mp4 = Path(tmp) / "no_nb_frames.mp4"
                mp4.write_bytes(b"\x00" * 4096)
                seen_argvs: list[list[str]] = []

                def fake_run(argv, capture_output=True, text=True, timeout=None):
                    seen_argvs.append(list(argv))
                    if len(seen_argvs) == 1:
                        stream = {"codec_name": "hevc", "width": 1280, "height": 720, "duration": "15.5"}
                        if missing_val is not None:
                            stream["nb_frames"] = missing_val
                        payload = {"streams": [stream], "format": {"duration": "15.5", "size": "4096"}}
                    else:
                        payload = {
                            "streams": [
                                {
                                    "codec_name": "hevc",
                                    "width": 1280,
                                    "height": 720,
                                    "nb_read_packets": "930",
                                    "duration": "15.5",
                                }
                            ],
                            "format": {"duration": "15.5", "size": "4096"},
                        }
                    return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

                with mock.patch("phonelab.record.subprocess.run", side_effect=fake_run):
                    info = _probe_video(mp4)

                self.assertEqual(len(seen_argvs), 2)
                self.assertNotIn("-count_frames", seen_argvs[0])
                self.assertNotIn("-count_packets", seen_argvs[0])
                self.assertIn("-count_packets", seen_argvs[1])
                self.assertNotIn("-count_frames", seen_argvs[1])
                self.assertEqual(info["codec"], "hevc")
                self.assertEqual(info["frame_count"], 930)
                self.assertEqual(info["duration_s"], 15.5)
                self.assertEqual(info["frame_count_source"], "packet_count")

    def test_probe_timeout_scales_above_30s_for_large_files_and_caps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            small = Path(tmp) / "small.mp4"
            small.write_bytes(b"")
            self.assertEqual(_probe_timeout_s(small), PROBE_TIMEOUT_FLOOR_S)

            # Sparse 400 MiB file (simulates high-bitrate 40 Mbps screen recording without using disk blocks)
            large = Path(tmp) / "large.mp4"
            with large.open("wb") as fh:
                fh.truncate(400 * 1024 * 1024)
            t_large = _probe_timeout_s(large)
            self.assertGreater(t_large, 30.0)
            self.assertAlmostEqual(t_large, 70.0, places=2)

            t_large_with_dur = _probe_timeout_s(large, expected_duration_s=90)
            self.assertGreater(t_large_with_dur, t_large)
            self.assertAlmostEqual(t_large_with_dur, 92.5, places=2)

            # Very huge file is cleanly bounded by PROBE_TIMEOUT_CAP_S
            huge = Path(tmp) / "huge.mp4"
            with huge.open("wb") as fh:
                fh.truncate(4000 * 1024 * 1024)
            self.assertEqual(_probe_timeout_s(huge, expected_duration_s=600), PROBE_TIMEOUT_CAP_S)

            # Verify _probe_video forwards scaled timeout and explicit override
            captured_timeouts: list[float] = []

            def fake_run(argv, capture_output=True, text=True, timeout=None):
                captured_timeouts.append(float(timeout))
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "streams": [
                                {
                                    "codec_name": "h264",
                                    "width": 1080,
                                    "height": 1920,
                                    "nb_frames": "100",
                                    "duration": "2.0",
                                }
                            ]
                        }
                    ),
                    stderr="",
                )

            with mock.patch("phonelab.record.subprocess.run", side_effect=fake_run):
                _probe_video(large)
                _probe_video(large, probe_timeout_s=123.5)
            self.assertEqual(captured_timeouts, [70.0, 123.5])

    def test_probe_video_rejects_empty_invalid_and_timed_out_streams(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "bad.mp4"
            mp4.write_bytes(b"bad")

            bad_payloads = [
                {"streams": []},
                {"streams": [{"codec_name": "h264", "width": 0, "height": 1080, "nb_frames": "10", "duration": "1.0"}]},
                {"streams": [{"codec_name": "h264", "width": 320, "height": 240, "nb_frames": "0", "duration": "1.0"}]},
                {"streams": [{"codec_name": "h264", "width": 320, "height": 240, "nb_frames": "10", "duration": "0"}]},
            ]
            for payload in bad_payloads:
                with self.subTest(payload=payload):
                    res = SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
                    with mock.patch("phonelab.record.subprocess.run", return_value=res):
                        with self.assertRaises(RecordError):
                            _probe_video(mp4)

            with mock.patch(
                "phonelab.record.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["ffprobe"], timeout=30),
            ):
                with self.assertRaisesRegex(RecordError, "timed out"):
                    _probe_video(mp4)

            with mock.patch(
                "phonelab.record.subprocess.run",
                return_value=SimpleNamespace(returncode=1, stdout="", stderr="invalid data"),
            ):
                with self.assertRaisesRegex(RecordError, "ffprobe failed"):
                    _probe_video(mp4)


class FocusCallShadeGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.displays = [
            Display("4619827677550801152", "local:1", "Inner Display", "physical", 0, 240, 320, "ON", None, 40, "human", True, "inner"),
        ]

    def test_clean_foreground_matching_allowed_packages_passes_and_ignores_historical_logs(self) -> None:
        adb = _GuardFakeAdb(
            window_displays=_win_displays("Window{11aa u0 com.example.target/com.example.target.MainActivity}"),
            activity=_activity_dump("com.example.target"),
            telephony=_telephony_dump(
                "0",
                extra_phone_state="0",
                local_logs="  2026-12-27 10:00:00 onCallStateChanged: mCallState=2 CALL_STATE_OFFHOOK",
            ),
        )
        obs = observe_foreground_guard(adb, allowed_packages=("com.example.target",))
        self.assertEqual(obs["schema"], FOREGROUND_GUARD_SCHEMA)
        self.assertTrue(obs["ok"])
        self.assertFalse(obs["interrupted"])
        self.assertIsNone(obs["interruption_reason"])
        self.assertTrue(obs["observable"])
        self.assertFalse(obs["active_call"])
        self.assertEqual(obs["call_state"], "idle")
        self.assertFalse(obs["notification_shade_visible"])
        self.assertEqual(obs["foreground_package"], "com.example.target")

        res = assert_foreground_uninterrupted(adb, allowed_packages=("com.example.target",))
        self.assertTrue(res["ok"])

    def test_notification_shade_expanded_raises_owner_handoff_exit_20(self) -> None:
        cases = (
            ("focused_shade", _win_displays("Window{22bb u0 NotificationShade}")),
            ("focused_status_bar", _win_displays("Window{22bb u0 StatusBar}")),
            (
                "expanded_flag",
                _win_displays(
                    "Window{11aa u0 com.example.target/com.example.target.MainActivity}",
                    extra="mPanelExpanded=true",
                ),
            ),
        )
        for label, win_text in cases:
            with self.subTest(case=label):
                adb = _GuardFakeAdb(
                    window_displays=win_text,
                    activity=_activity_dump("com.example.target"),
                    telephony=_telephony_dump("0"),
                )
                with self.assertRaises(OwnerHandoff) as ctx:
                    assert_foreground_uninterrupted(adb, allowed_packages=("com.example.target",), phase="pre_capture")
                exc = ctx.exception
                self.assertEqual(exc.exit_code, OWNER_HANDOFF_EXIT_CODE)
                self.assertEqual(exc.code, WAIT_UNLOCK)
                self.assertEqual(exc.details["interruption_reason"], INTERRUPTION_NOTIFICATION_SHADE)
                self.assertEqual(exc.details["phase"], "pre_capture")
                payload = exc.to_payload(command="capture")
                self.assertEqual(payload["schema"], HANDOFF_SCHEMA)
                self.assertFalse(payload["retryable"])
                self.assertTrue(payload["requires_human"])
                self.assertIn("notification shade", payload["resume_instruction"].lower())

    def test_active_and_ringing_calls_raise_owner_handoff_exit_20(self) -> None:
        call_dumps = (
            ("ringing_num", _telephony_dump("1")),
            ("offhook_num", _telephony_dump("2")),
            ("dual_sim_slot1_offhook", _telephony_dump("0", extra_phone_state="2")),
            ("ringing_token", "last known state:\n  mCallState=CALL_STATE_RINGING\n"),
            ("offhook_token", "last known state:\n  OFFHOOK\n"),
        )
        for label, tel_text in call_dumps:
            with self.subTest(case=label):
                adb = _GuardFakeAdb(
                    window_displays=_win_displays("Window{11aa u0 com.example.target/com.example.target.MainActivity}"),
                    activity=_activity_dump("com.example.target"),
                    telephony=tel_text,
                )
                with self.assertRaises(OwnerHandoff) as ctx:
                    assert_foreground_uninterrupted(adb, allowed_packages=("com.example.target",))
                self.assertEqual(ctx.exception.exit_code, 20)
                self.assertEqual(ctx.exception.code, WAIT_UNLOCK)
                self.assertEqual(ctx.exception.details["interruption_reason"], INTERRUPTION_ACTIVE_CALL)
                self.assertIn("call", ctx.exception.resume_instruction.lower())

    def test_non_allowed_foreground_raises_owner_handoff_exit_20(self) -> None:
        adb = _GuardFakeAdb(
            window_displays=_win_displays(
                "Window{33cc u0 com.example.other/com.example.other.ChatActivity}",
                focused_app="com.example.other/.ChatActivity",
            ),
            activity=_activity_dump("com.example.other"),
            telephony=_telephony_dump("0"),
            serial="SYNTH_SECRET_SER_77",
        )
        with self.assertRaises(OwnerHandoff) as ctx:
            assert_foreground_uninterrupted(adb, allowed_packages=("com.example.target",))
        exc = ctx.exception
        self.assertEqual(exc.exit_code, 20)
        self.assertEqual(exc.code, WAIT_UNLOCK)
        self.assertEqual(exc.details["interruption_reason"], INTERRUPTION_NON_ALLOWED_FOREGROUND)
        self.assertEqual(exc.details["foreground_package"], "com.example.other")
        self.assertNotIn("SYNTH_SECRET_SER_77", json.dumps(exc.to_payload()))

        # Bare package window title (without /Activity) is also caught
        adb_bare = _GuardFakeAdb(
            window_displays=_win_displays("Window{44dd u0 com.example.other}"),
            activity=_activity_dump("com.example.target"),
            telephony=_telephony_dump("0"),
        )
        with self.assertRaises(OwnerHandoff) as ctx_bare:
            assert_foreground_uninterrupted(adb_bare, allowed_packages=("com.example.target",))
        self.assertEqual(ctx_bare.exception.details["interruption_reason"], INTERRUPTION_NON_ALLOWED_FOREGROUND)
        self.assertEqual(ctx_bare.exception.details["foreground_package"], "com.example.other")

    def test_empty_or_failing_dumpsys_fails_conservatively(self) -> None:
        # Empty outputs fail closed
        adb_empty = _GuardFakeAdb(window_displays="", activity="", telephony="")
        with self.assertRaises(OwnerHandoff) as ctx_empty:
            assert_foreground_uninterrupted(adb_empty)
        self.assertEqual(ctx_empty.exception.exit_code, 20)
        self.assertEqual(ctx_empty.exception.details["interruption_reason"], INTERRUPTION_PROBE_UNAVAILABLE)

        # Telephony shell failure fails closed (never silently ignore calls)
        adb_tel_err = _GuardFakeAdb(
            window_displays=_win_displays("Window{11aa u0 com.example.target/.MainActivity}"),
            activity=_activity_dump("com.example.target"),
            telephony=AdbError("telephony service unavailable"),
        )
        with self.assertRaises(OwnerHandoff) as ctx_err:
            assert_foreground_uninterrupted(adb_tel_err, allowed_packages=("com.example.target",))
        self.assertEqual(ctx_err.exception.exit_code, 20)
        self.assertEqual(ctx_err.exception.details["interruption_reason"], INTERRUPTION_PROBE_UNAVAILABLE)
        self.assertIn("telephony_registry", ctx_err.exception.details["probe_errors"])

        # Fallback from empty window displays to window windows works cleanly
        adb_fallback = _GuardFakeAdb(
            window_displays="",
            window_windows=_win_displays("Window{11aa u0 com.example.target/.MainActivity}"),
            activity="",
            telephony=_telephony_dump("0"),
        )
        obs = assert_foreground_uninterrupted(adb_fallback, allowed_packages=("com.example.target",))
        self.assertTrue(obs["ok"])
        self.assertEqual(obs["foreground_package"], "com.example.target")

    def test_capture_still_focus_guard_clean_and_post_capture_spoilage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Clean guarded capture succeeds and embeds focus_guard metadata
            adb_ok = _GuardFakeAdb(
                window_displays=_win_displays("Window{11aa u0 com.example.target/.MainActivity}"),
                activity=_activity_dump("com.example.target"),
                telephony=_telephony_dump("0"),
            )
            out_ok = Path(tmp) / "clean.png"
            res = capture_still(
                adb_ok,
                out_path=out_ok,
                assert_nonblack=True,
                min_bytes=500,
                displays=self.displays,
                focus_guard=True,
                allowed_packages=("com.example.target",),
            )
            self.assertTrue(res["ok"])
            self.assertTrue(out_ok.is_file())
            self.assertTrue(res["focus_guard"]["ok"])
            self.assertEqual(res["focus_guard"]["allowed_packages"], ["com.example.target"])

            # 2. Mid-capture spoilage removes spoiled PNG and leaves no clean manifest
            adb_spoiled = _GuardFakeAdb(
                window_displays=[
                    _win_displays("Window{11aa u0 com.example.target/.MainActivity}"),
                    _win_displays("Window{22bb u0 NotificationShade}"),
                ],
                activity=_activity_dump("com.example.target"),
                telephony=_telephony_dump("0"),
            )
            out_spoiled = Path(tmp) / "spoiled.png"
            with self.assertRaises(OwnerHandoff) as ctx:
                capture_still(
                    adb_spoiled,
                    out_path=out_spoiled,
                    displays=self.displays,
                    focus_guard=True,
                    allowed_packages=("com.example.target",),
                )
            self.assertEqual(ctx.exception.exit_code, 20)
            self.assertEqual(ctx.exception.details["interruption_reason"], INTERRUPTION_NOTIFICATION_SHADE)
            self.assertEqual(ctx.exception.details["phase"], "post_capture")
            self.assertFalse(out_spoiled.exists())
            self.assertFalse(out_spoiled.with_suffix(".json").exists())

            # 3. Default focus_guard=False runs zero guard dumpsys calls
            adb_unguarded = _GuardFakeAdb()
            out_ung = Path(tmp) / "unguarded.png"
            res_ung = capture_still(adb_unguarded, out_path=out_ung, displays=self.displays)
            self.assertTrue(res_ung["ok"])
            self.assertEqual(adb_unguarded.shell_calls, [])
            self.assertNotIn("focus_guard", res_ung)

    def test_record_screen_mid_recording_spoilage_raises_exit_20_and_cleans_remote(self) -> None:
        self.assertIs(record_screen, record_clip)
        with tempfile.TemporaryDirectory() as tmp:
            out_mp4 = Path(tmp) / "spoiled.mp4"
            adb = _GuardFakeAdb(
                window_displays=_win_displays("Window{11aa u0 com.example.target/.MainActivity}"),
                activity=_activity_dump("com.example.target"),
                # Clean before recording, ringing call arrives mid-recording!
                telephony=[_telephony_dump("0"), _telephony_dump("1")],
            )
            with self.assertRaises(OwnerHandoff) as ctx:
                record_screen(
                    adb,
                    duration_s=5,
                    out_path=out_mp4,
                    displays=self.displays,
                    focus_guard=True,
                    allowed_packages=("com.example.target",),
                )
            exc = ctx.exception
            self.assertEqual(exc.exit_code, OWNER_HANDOFF_EXIT_CODE)
            self.assertEqual(exc.code, WAIT_UNLOCK)
            self.assertEqual(exc.details["interruption_reason"], INTERRUPTION_ACTIVE_CALL)
            self.assertEqual(exc.details["phase"], "post_record")

            # Remote temp file cleanup still ran in finally, and no local clip/manifest was written
            rm_cmds = [c for c in adb.shell_calls if c[:2] == ("rm", "-f")]
            self.assertEqual(len(rm_cmds), 1)
            self.assertEqual(adb.run_calls, [])
            self.assertFalse(out_mp4.exists())
            self.assertFalse(out_mp4.with_suffix(".json").exists())


class FailureTaxonomyAndReceiptsTests(unittest.TestCase):
    def test_closed_8_class_taxonomy_and_retry_policy_invariants(self) -> None:
        expected_classes = (
            FAILURE_BOOT_READINESS,
            FAILURE_APP_EXIT,
            FAILURE_HARNESS_CONFIG_ERROR,
            FAILURE_CAPTURE_FAILURE,
            FAILURE_TRANSPORT_LOSS,
            FAILURE_THERMAL_STOP,
            FAILURE_OWNER_INTERRUPTION,
            FAILURE_SUSPECTED_DRIVER_FAULT,
        )
        self.assertEqual(len(FAILURE_CLASSES), 8)
        self.assertEqual(FAILURE_CLASSES, expected_classes)
        self.assertEqual(set(FAILURE_RETRY_POLICIES.keys()), set(expected_classes))

        non_retryable = {
            FAILURE_OWNER_INTERRUPTION,
            FAILURE_THERMAL_STOP,
            FAILURE_TRANSPORT_LOSS,
            FAILURE_HARNESS_CONFIG_ERROR,
            FAILURE_SUSPECTED_DRIVER_FAULT,
        }
        for cls_name in FAILURE_CLASSES:
            pol = get_failure_retry_policy(cls_name)
            self.assertIsInstance(pol, RetryPolicy)
            self.assertEqual(pol.failure_class, cls_name)
            if cls_name in non_retryable:
                self.assertFalse(pol.retryable, cls_name)
                self.assertEqual(pol.max_retries, 0, cls_name)
            else:
                self.assertTrue(pol.retryable, cls_name)
                self.assertEqual(pol.max_retries, 1, cls_name)

        self.assertTrue(FAILURE_RETRY_POLICIES[FAILURE_OWNER_INTERRUPTION].requires_owner_auth)
        self.assertEqual(FAILURE_RETRY_POLICIES[FAILURE_OWNER_INTERRUPTION].default_exit_code, 20)
        self.assertFalse(FAILURE_RETRY_POLICIES[FAILURE_BOOT_READINESS].driver_causation_allowed)
        self.assertFalse(FAILURE_RETRY_POLICIES[FAILURE_APP_EXIT].driver_causation_allowed)
        self.assertTrue(FAILURE_RETRY_POLICIES[FAILURE_SUSPECTED_DRIVER_FAULT].driver_causation_allowed)

        # Deterministic JSON-serializable outcomes + retry exhaustion accounting
        out0 = classify_failure_outcome(FAILURE_BOOT_READINESS, reason="startup_timeout", retry_attempt=0)
        out1 = classify_failure_outcome(FAILURE_BOOT_READINESS, reason="startup_timeout", retry_attempt=1)
        self.assertEqual(out0["schema"], FAILURE_OUTCOME_SCHEMA)
        self.assertTrue(out0["can_retry"])
        self.assertEqual(out0["retries_remaining"], 1)
        self.assertFalse(out0["driver_causation_allowed"])
        self.assertFalse(out1["can_retry"])
        self.assertEqual(out1["retries_remaining"], 0)
        self.assertEqual(json.loads(json.dumps(out0)), out0)

        # OwnerHandoff classification helper
        ho_unlock = OwnerHandoff(WAIT_UNLOCK, device="synth-personal", details={"interruption_reason": "active_call"})
        classified_owner = classify_owner_handoff(ho_unlock, stage="record")
        self.assertEqual(classified_owner["failure_class"], FAILURE_OWNER_INTERRUPTION)
        self.assertEqual(classified_owner["exit_code"], 20)
        self.assertFalse(classified_owner["retryable"])
        self.assertTrue(classified_owner["requires_owner_auth"])

        ho_usb = OwnerHandoff(WAIT_USB_REPLUG, device="synth-lab")
        classified_usb = classify_owner_handoff(ho_usb)
        self.assertEqual(classified_usb["failure_class"], FAILURE_TRANSPORT_LOSS)
        self.assertEqual(classified_usb["exit_code"], 20)
        self.assertFalse(classified_usb["retryable"])
        self.assertEqual(classified_usb["max_retries"], 0)

        with self.assertRaises(ValueError):
            get_failure_retry_policy("not_a_real_class")
        with self.assertRaises(ValueError):
            classify_failure_outcome(FAILURE_OWNER_INTERRUPTION, exit_code=1)

    def test_session_receipt_failure_outcome_validation_and_backwards_compat(self) -> None:
        # 1. Backwards-compatible receipt without failure_outcome
        plain = build_session_receipt(workload="frame-pace", variant="A")
        self.assertEqual(plain["schema"], RECEIPT_SCHEMA)
        self.assertNotIn("failure_outcome", plain)
        validated_plain = validate_session_receipt(plain)
        self.assertNotIn("failure_outcome", validated_plain)
        self.assertNotIn("failure:", format_session_summary(validated_plain))

        # 2. Receipt with valid failure_outcome + path/serial scrubbing
        fake_host = _synth_host_path()
        fo = classify_failure_outcome(
            FAILURE_OWNER_INTERRUPTION,
            reason=f"active_call from {fake_host} on adb -s SYNTH_TEST_REC_01",
            stage="record",
            details={"interruption_reason": "active_call"},
        )
        with_fo = build_session_receipt(
            workload="frame-pace",
            variant="B",
            teardown_disposition="restored",
            failure_outcome=fo,
        )
        self.assertEqual(with_fo["failure_outcome"]["failure_class"], FAILURE_OWNER_INTERRUPTION)
        self.assertEqual(with_fo["failure_outcome"]["exit_code"], 20)
        self.assertFalse(with_fo["failure_outcome"]["retryable"])
        self.assertEqual(with_fo["failure_outcome"]["max_retries"], 0)
        self.assertNotIn(fake_host, json.dumps(with_fo))
        self.assertNotIn("SYNTH_TEST_REC_01", json.dumps(with_fo))
        self.assertIn("failure: owner_interruption (retryable=false, max_retries=0, exit_code=20)", format_session_summary(with_fo))

        validated_fo = validate_session_receipt(with_fo)
        self.assertEqual(validated_fo["failure_outcome"]["failure_class"], FAILURE_OWNER_INTERRUPTION)

        # 3. Minimal valid failure_outcome dict normalizes cleanly
        minimal_rec = build_session_receipt(
            workload="frame-pace",
            variant="A",
            failure_outcome={"failure_class": FAILURE_THERMAL_STOP, "reason": "soc_over_limit"},
        )
        self.assertEqual(minimal_rec["failure_outcome"]["retryable"], False)
        self.assertEqual(minimal_rec["failure_outcome"]["max_retries"], 0)
        self.assertEqual(minimal_rec["failure_outcome"]["exit_code"], 4)

        # 4. Reject unknown failure_class and policy contradictions in both build & validate
        bad_outcomes = [
            {"failure_class": "mystery_gremlin"},
            {"failure_class": FAILURE_OWNER_INTERRUPTION, "retryable": True},
            {"failure_class": FAILURE_OWNER_INTERRUPTION, "can_retry": True},
            {"failure_class": FAILURE_OWNER_INTERRUPTION, "retries_remaining": 1},
            {"failure_class": FAILURE_THERMAL_STOP, "max_retries": 2},
            {"failure_class": FAILURE_BOOT_READINESS, "driver_causation_allowed": True},
            {"failure_class": FAILURE_APP_EXIT, "driver_causation_allowed": True},
            {"failure_class": FAILURE_OWNER_INTERRUPTION, "requires_owner_auth": False},
            {"failure_class": FAILURE_OWNER_INTERRUPTION, "exit_code": 1},
        ]
        for bad in bad_outcomes:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_failure_outcome(bad)
                with self.assertRaises(ValueError):
                    build_session_receipt(workload="w", variant="A", failure_outcome=bad)
                tampered = dict(plain)
                tampered["failure_outcome"] = bad
                with self.assertRaises(ValueError):
                    validate_session_receipt(tampered)


class FocusGuardCliIntegrationTests(unittest.TestCase):
    def _run_cli(self, argv: list[str], fake_adb: _GuardFakeAdb) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with (
            mock.patch("phonelab.__main__._resolve_adb", return_value=fake_adb),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = cli_main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_command_count_stays_48_and_typed_parity_has_zero_drift(self) -> None:
        parser = build_parser(raise_on_error=True)
        self.assertEqual(verify_typed_spec_parity(parser), [])
        payload = build_describe_payload(parser)
        self.assertEqual(payload["command_count"], 48)
        by_name = {c["command"]: c for c in payload["commands"]}
        for cmd in ("capture", "record"):
            arg_names = {a["name"] for a in by_name[cmd]["args"]}
            self.assertIn("--focus-guard", arg_names)
            self.assertIn("--allowed-package", arg_names)

    def test_cli_capture_focus_guard_exit_20_and_clean_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_ok = Path(tmp) / "cli_ok.png"
            adb_ok = _GuardFakeAdb(
                window_displays=_win_displays("Window{11aa u0 com.example.target/.MainActivity}"),
                activity=_activity_dump("com.example.target"),
                telephony=_telephony_dump("0"),
            )
            rc, stdout, stderr = self._run_cli(
                [
                    "--json",
                    "capture",
                    "--display",
                    "0",
                    "--out",
                    str(out_ok),
                    "--focus-guard",
                    "--allowed-package",
                    "com.example.target",
                    "--min-bytes",
                    "500",
                ],
                adb_ok,
            )
            self.assertEqual(rc, 0, stderr)
            data = json.loads(stdout)
            self.assertTrue(data["ok"])
            self.assertTrue(data["focus_guard"]["ok"])

            # Notification shade triggers exit 20 with structured JSON handoff
            out_blocked = Path(tmp) / "cli_blocked.png"
            adb_shade = _GuardFakeAdb(
                window_displays=_win_displays("Window{22bb u0 NotificationShade}"),
                activity=_activity_dump("com.example.target"),
                telephony=_telephony_dump("0"),
            )
            rc2, stdout2, _ = self._run_cli(
                [
                    "--json",
                    "capture",
                    "--display",
                    "0",
                    "--out",
                    str(out_blocked),
                    "--focus-guard",
                    "--allowed-package",
                    "com.example.target",
                ],
                adb_shade,
            )
            self.assertEqual(rc2, 20)
            payload2 = json.loads(stdout2)
            self.assertEqual(payload2["schema"], HANDOFF_SCHEMA)
            self.assertEqual(payload2["exit_code"], 20)
            self.assertEqual(payload2["handoff_code"], WAIT_UNLOCK)
            self.assertEqual(payload2["details"]["interruption_reason"], INTERRUPTION_NOTIFICATION_SHADE)
            self.assertFalse(out_blocked.exists())

            # --allowed-package implies --focus-guard and rejects non-allowed foreground with exit 20
            adb_other = _GuardFakeAdb(
                window_displays=_win_displays(
                    "Window{33cc u0 com.example.other/.MainActivity}",
                    focused_app="com.example.other/.MainActivity",
                ),
                activity=_activity_dump("com.example.other"),
                telephony=_telephony_dump("0"),
            )
            rc3, stdout3, _ = self._run_cli(
                [
                    "--json",
                    "capture",
                    "--display",
                    "0",
                    "--out",
                    str(Path(tmp) / "cli_other.png"),
                    "--allowed-package",
                    "com.example.target",
                ],
                adb_other,
            )
            self.assertEqual(rc3, 20)
            self.assertEqual(json.loads(stdout3)["details"]["interruption_reason"], INTERRUPTION_NON_ALLOWED_FOREGROUND)

    def test_cli_record_focus_guard_mid_recording_spoilage_exits_20_and_clean_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_spoiled = Path(tmp) / "cli_spoiled.mp4"
            adb_spoiled = _GuardFakeAdb(
                window_displays=_win_displays("Window{11aa u0 com.example.target/.MainActivity}"),
                activity=_activity_dump("com.example.target"),
                telephony=[_telephony_dump("0"), _telephony_dump("2")],
            )
            rc, stdout, _ = self._run_cli(
                [
                    "--json",
                    "record",
                    "--duration",
                    "2",
                    "--display",
                    "0",
                    "--out",
                    str(out_spoiled),
                    "--focus-guard",
                    "--allowed-package",
                    "com.example.target",
                ],
                adb_spoiled,
            )
            self.assertEqual(rc, 20)
            payload = json.loads(stdout)
            self.assertEqual(payload["schema"], HANDOFF_SCHEMA)
            self.assertEqual(payload["handoff_code"], WAIT_UNLOCK)
            self.assertEqual(payload["details"]["interruption_reason"], INTERRUPTION_ACTIVE_CALL)
            self.assertEqual(payload["details"]["phase"], "post_record")
            self.assertFalse(out_spoiled.exists())

            # Clean guarded CLI record passes and reports frame_count_source
            out_ok = Path(tmp) / "cli_ok.mp4"
            adb_ok = _GuardFakeAdb(
                window_displays=_win_displays("Window{11aa u0 com.example.target/.MainActivity}"),
                activity=_activity_dump("com.example.target"),
                telephony=_telephony_dump("0"),
            )
            fake_probe = {
                "codec": "h264",
                "width": 320,
                "height": 240,
                "frame_count": 60,
                "duration_s": 2.0,
                "frame_count_source": "container_nb_frames",
            }
            with (
                mock.patch("phonelab.record._probe_video", return_value=fake_probe),
                mock.patch("phonelab.record._extract_keyframe", return_value=_rich_png()),
            ):
                rc_ok, stdout_ok, stderr_ok = self._run_cli(
                    [
                        "--json",
                        "record",
                        "--duration",
                        "2",
                        "--display",
                        "0",
                        "--out",
                        str(out_ok),
                        "--focus-guard",
                        "--allowed-package",
                        "com.example.target",
                        "--no-keyframe",
                        "--no-assert-nonblack",
                    ],
                    adb_ok,
                )
            self.assertEqual(rc_ok, 0, stderr_ok)
            res_ok = json.loads(stdout_ok)
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["frame_count_source"], "container_nb_frames")
            self.assertTrue(res_ok["focus_guard"]["ok"])


if __name__ == "__main__":
    unittest.main()
