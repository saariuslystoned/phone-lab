"""Unit tests for phonelab.driving, modal dismissal, am start diagnostics, and Runner xy/pct/drag."""
from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from phonelab.adb import AdbError
from phonelab.displays import Display
from phonelab.driving import (
    DriveError,
    detect_blocking_modal,
    dismiss_blocking_modals,
    drag_xy,
    handle_driving_cli,
    launch_activity,
    parse_am_start_error,
    parse_pct,
    parse_xy,
    register_driving_cli,
    resolve_coordinates,
    send_key,
    swipe_xy,
    tap_xy,
)
from phonelab.replay import RunWriter, Runner
from phonelab.sessions import Registry
from phonelab.trails import Step

FOLD_INNER = Display(
    sf_id="0", unique_id="local:0", name="Inner Display", kind="physical",
    logical_id=0, width=2076, height=2152, state="ON", owner=None,
    status_bar_px=60, role="human",
)
FOLD_COVER_OFF = Display(
    sf_id="1", unique_id="local:1", name="Outer Display", kind="physical",
    logical_id=1, width=1080, height=2400, state="OFF", owner=None,
    status_bar_px=0, role="human",
)
AGENT_DISPLAY = Display(
    sf_id="2", unique_id="virtual:com.android.shell,2000,Cua agent,98",
    name="Cua agent", kind="virtual", logical_id=98, width=1080, height=1920,
    state="ON", owner="com.android.shell", status_bar_px=0, role="agent",
)


def setUpModule():
    # CLI calls without --lock-dir must not touch the live device-lock directory.
    lock_dir = unittest.enterModuleContext(tempfile.TemporaryDirectory())
    unittest.enterModuleContext(patch.dict(os.environ, {"PHONELAB_LOCK_DIR": lock_dir}))


class FakeAdb:
    def __init__(self, *, am_out: str = "Status: ok\n", trees: list[dict] | None = None) -> None:
        self.serial = "SECRET_SERIAL"
        self.calls: list[tuple[str, ...]] = []
        self.am_out = am_out
        self.trees = list(trees or [])

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>")

    def shell(self, *args: str, timeout: float = 15) -> str:
        self.calls.append(tuple(args))
        if args and args[0] == "am" and len(args) > 1 and args[1] == "start":
            return self.am_out
        return ""


class DrivingUnitTests(unittest.TestCase):
    def test_parse_xy_and_pct_validation(self):
        self.assertEqual(parse_xy("540, 263"), (540, 263))
        self.assertEqual(parse_xy("1080x1920"), (1080, 1920))
        self.assertEqual(parse_pct("0.5, 0.25"), (0.5, 0.25))
        with self.assertRaises(DriveError):
            parse_xy("bad")
        with self.assertRaises(DriveError):
            parse_xy("-1,10")
        with self.assertRaises(DriveError):
            parse_pct("1.2,0.5")
        with self.assertRaises(DriveError):
            parse_pct("-0.1,0.5")

    def test_resolve_coordinates_bounds_and_foldable_posture(self):
        self.assertEqual(resolve_coordinates(AGENT_DISPLAY, xy="540,960"), (540, 960))
        self.assertEqual(resolve_coordinates(AGENT_DISPLAY, pct="0.5,0.25"), (540, 480))
        self.assertEqual(resolve_coordinates(AGENT_DISPLAY, pct="1.0,1.0"), (1079, 1919))

        # Foldable list with OFF cover display auto-selects ON inner display (2076x2152)
        self.assertEqual(
            resolve_coordinates([FOLD_COVER_OFF, FOLD_INNER, AGENT_DISPLAY], pct="0.5,0.5"),
            (1038, 1076),
        )

        # Out-of-bounds rejected
        with self.assertRaises(DriveError):
            resolve_coordinates(AGENT_DISPLAY, xy="1080,100")
        with self.assertRaises(DriveError):
            resolve_coordinates(AGENT_DISPLAY, xy="100,1920")
        with self.assertRaises(DriveError):
            resolve_coordinates(FOLD_COVER_OFF, xy="100,100")
        with self.assertRaises(DriveError):
            resolve_coordinates(AGENT_DISPLAY, xy="10,10", pct="0.5,0.5")
        with self.assertRaises(DriveError):
            resolve_coordinates(AGENT_DISPLAY)

    def test_input_d_actions(self):
        adb = FakeAdb()
        res_tap = tap_xy(adb, 100, 200, logical_id=2)
        res_swipe = swipe_xy(adb, 10, 20, 30, 40, duration_ms=250, logical_id=2)
        res_drag = drag_xy(adb, 50, 60, 150, 160, duration_ms=600, logical_id=2)
        res_dnd = drag_xy(adb, 50, 60, 150, 160, duration_ms=600, logical_id=2, drag_and_drop=True)
        res_key = send_key(adb, "KEYCODE_BACK", logical_id=2)

        self.assertTrue(all(r["ok"] for r in (res_tap, res_swipe, res_drag, res_dnd, res_key)))
        self.assertEqual(adb.calls, [
            ("input", "-d", "2", "tap", "100", "200"),
            ("input", "-d", "2", "swipe", "10", "20", "30", "40", "250"),
            ("input", "-d", "2", "swipe", "50", "60", "150", "160", "600"),
            ("input", "-d", "2", "draganddrop", "50", "60", "150", "160", "600"),
            ("input", "-d", "2", "keyevent", "KEYCODE_BACK"),
        ])

    def test_parse_am_start_error_diagnostics(self):
        self.assertIsNone(parse_am_start_error("Starting: Intent {...}\nStatus: ok\n", "com.ex.app"))
        self.assertIsNone(
            parse_am_start_error(
                "Warning: Activity not started, its current task has been brought to the front\nStatus: ok\n",
                "com.ex.app",
            )
        )
        sec = parse_am_start_error(
            "java.lang.SecurityException: Permission Denial: starting Intent not exported",
            "com.ex.app",
            ".HiddenActivity",
        )
        self.assertIn("SecurityException", sec)
        self.assertIn("exported", sec)

        anf = parse_am_start_error(
            "android.content.ActivityNotFoundException: Unable to find explicit activity class {com.ex.app/.Missing}",
            "com.ex.app",
            ".Missing",
        )
        self.assertIn("ActivityNotFoundException", anf)
        self.assertIn("AndroidManifest.xml", anf)

        et3 = parse_am_start_error(
            "Error type 3\nError: Activity class {com.ex.app/.Bad} does not exist.",
            "com.ex.app",
            ".Bad",
        )
        self.assertIn("Error type 3", et3)

    def test_launch_activity_success_and_error(self):
        adb_ok = FakeAdb(am_out="Starting: Intent { cmp=com.ex.app/.Main }\nStatus: ok\n")
        res = launch_activity(adb_ok, "com.ex.app", ".Main", logical_id=0, fresh=True, extras={"mode": "test"})
        self.assertTrue(res["ok"])
        self.assertEqual(adb_ok.calls[0], ("am", "force-stop", "com.ex.app"))
        self.assertIn("am", adb_ok.calls[1])

        adb_sec = FakeAdb(am_out="java.lang.SecurityException: Permission Denial: not exported")
        with self.assertRaises(DriveError) as ctx:
            launch_activity(adb_sec, "com.ex.app", ".Private")
        self.assertIn("SecurityException", str(ctx.exception))

        # AdbError path also runs parse_am_start_error diagnostics and redacts serial
        class ErrAdb(FakeAdb):
            def shell(self, *args, timeout=15):
                from phonelab.adb import AdbError
                raise AdbError(f"Error type 3 on {self.serial}: Activity class does not exist")

        with self.assertRaises(DriveError) as ctx_err:
            launch_activity(ErrAdb(), "com.ex.app", ".Missing")
        self.assertIn("Error type 3", str(ctx_err.exception))
        self.assertNotIn("SECRET_SERIAL", str(ctx_err.exception))

    def test_package_launch_resolves_alias_and_preserves_display(self):
        package = "com.winlator.cmod"
        component = f"{package}/com.winlator.MainActivity"
        adb = FakeAdb()
        with patch.object(adb, "shell", side_effect=[f"priority=0\n{component}\n", "Status: ok\n"]) as shell:
            result = launch_activity(adb, package, logical_id=98)
        self.assertTrue(result["ok"])
        resolve, start = [c.args for c in shell.call_args_list]
        self.assertIn("resolve-activity", resolve)
        self.assertIn("android.intent.category.LAUNCHER", resolve)
        self.assertIn(package, resolve)
        self.assertEqual(start[:5], ("am", "start", "-W", "--display", "98"))
        self.assertEqual(start[start.index("-n") + 1], component)

    def test_package_launch_fallback_never_targets_another_package(self):
        for resolution in ("No activity found", "com.other.app/.Launcher", AdbError("unsupported resolver")):
            with self.subTest(resolution=resolution), patch.object(
                FakeAdb, "shell", side_effect=[resolution, "Status: ok\n"]
            ) as shell:
                launch_activity(FakeAdb(), "com.example.app")
                start = shell.call_args.args
                self.assertIn("android.intent.category.LAUNCHER", start)
                self.assertEqual(start[start.index("-p") + 1], "com.example.app")
                self.assertNotIn("-n", start)

    def test_package_launch_failure_identifies_target(self):
        adb = FakeAdb()
        failure = AdbError("adb shell am failed: exit 1")
        with patch.object(adb, "shell", side_effect=["No activity found", failure]):
            with self.assertRaises(DriveError) as ctx:
                launch_activity(adb, "com.example.app")
        self.assertIn("com.example.app", str(ctx.exception))
        self.assertIn("exit 1", str(ctx.exception))

    def test_modal_retries_missing_xml_then_closes_crash_dialog(self):
        xml = ('<hierarchy><node text="Example keeps stopping">'
               '<node resource-id="android:id/aerr_close" text="Close app" bounds="[20,40][60,80]"/>'
               '</node></hierarchy>')
        adb = FakeAdb()
        replies = ["", AdbError("No such file or directory"), "", "", xml, "", ""]
        with patch.object(adb, "shell", side_effect=replies) as shell:
            result = dismiss_blocking_modals(adb, max_attempts=2)
        self.assertTrue(result["ok"])
        self.assertEqual(result["dismissed"][0]["kind"], "anr")
        self.assertEqual([c.args[0] for c in shell.call_args_list],
                         ["uiautomator", "cat", "rm", "uiautomator", "cat", "rm", "input"])
        self.assertEqual(shell.call_args.args, ("input", "-d", "0", "tap", "40", "60"))

    def test_modal_missing_xml_exhaustion_returns_redacted_cli_error_without_input(self):
        adb = FakeAdb()
        args = argparse.Namespace(command="dismiss-modals", max_attempts=2, anr_action="close", json=True)
        failure = AdbError(f"No such file or directory on {adb.serial}")
        out = io.StringIO()
        with (
            patch("phonelab.driving.inventory", return_value=[FOLD_INNER]),
            patch.object(adb, "shell", side_effect=["", failure, ""] * 2) as shell,
            redirect_stdout(out),
        ):
            rc = handle_driving_cli(args, adb)
        self.assertEqual(rc, 1)
        result = json.loads(out.getvalue())
        self.assertFalse(result["ok"])
        self.assertIn("No such file", result["error"])
        self.assertNotIn(adb.serial, out.getvalue())
        self.assertEqual([c.args[0] for c in shell.call_args_list], ["uiautomator", "cat", "rm"] * 2)

    def test_detect_and_dismiss_blocking_modals(self):
        elf_tree = {
            "ok": True,
            "nodes": [
                {"i": 0, "w": 0, "package": "android", "text": "This app isn't compatible with 16 KB page size mode", "bounds": [50, 400, 1000, 600], "visible": True, "enabled": True},
                {"i": 1, "w": 0, "package": "android", "class": "android.widget.Button", "id": "android:id/button1", "text": "OK", "bounds": [700, 800, 950, 900], "clickable": True, "visible": True, "enabled": True},
            ],
        }
        legacy_tree = {
            "ok": True,
            "nodes": [
                {"i": 0, "w": 0, "package": "android", "text": "This app was built for an older version of Android and may not work properly.", "bounds": [50, 400, 1000, 600], "visible": True, "enabled": True},
                {"i": 1, "w": 0, "package": "android", "class": "android.widget.Button", "text": "Continue", "bounds": [700, 800, 950, 900], "clickable": True, "visible": True, "enabled": True},
            ],
        }
        anr_tree = {
            "ok": True,
            "nodes": [
                {"i": 0, "w": 0, "package": "android", "text": "Example App isn't responding", "bounds": [50, 400, 1000, 600], "visible": True, "enabled": True},
                {"i": 1, "w": 0, "package": "android", "class": "android.widget.Button", "id": "android:id/aerr_close", "text": "Close app", "bounds": [200, 800, 500, 900], "clickable": True, "visible": True, "enabled": True},
                {"i": 2, "w": 0, "package": "android", "class": "android.widget.Button", "id": "android:id/aerr_wait", "text": "Wait", "bounds": [600, 800, 900, 900], "clickable": True, "visible": True, "enabled": True},
            ],
        }

        m_elf = detect_blocking_modal(elf_tree)
        self.assertEqual(m_elf["kind"], "elf_16k")
        self.assertEqual(m_elf["tap"], [825, 850])

        m_leg = detect_blocking_modal(legacy_tree)
        self.assertEqual(m_leg["kind"], "legacy_target_sdk")
        self.assertEqual(m_leg["tap"], [825, 850])

        m_anr_close = detect_blocking_modal(anr_tree, anr_action="close")
        self.assertEqual(m_anr_close["kind"], "anr")
        self.assertEqual(m_anr_close["tap"], [350, 850])

        m_anr_wait = detect_blocking_modal(anr_tree, anr_action="wait")
        self.assertEqual(m_anr_wait["tap"], [750, 850])

        adb = FakeAdb()
        seq = iter([elf_tree, legacy_tree, {"ok": True, "nodes": []}])
        res = dismiss_blocking_modals(adb, logical_id=0, max_attempts=5, tree_fn=lambda _lid: next(seq))
        self.assertEqual(res["count"], 2)
        self.assertEqual([d["kind"] for d in res["dismissed"]], ["elf_16k", "legacy_target_sdk"])
        self.assertEqual(adb.calls, [
            ("input", "-d", "0", "tap", "825", "850"),
            ("input", "-d", "0", "tap", "825", "850"),
        ])

    def test_driving_cli_registration_and_dispatch(self):
        parser = argparse.ArgumentParser(prog="phonelab")
        sub = parser.add_subparsers(dest="command", required=True)
        dev = argparse.ArgumentParser(add_help=False)
        register_driving_cli(sub, dev)

        adb = FakeAdb()
        with patch("phonelab.driving.inventory", return_value=[FOLD_COVER_OFF, FOLD_INNER, AGENT_DISPLAY]):
            buf = io.StringIO()
            with redirect_stdout(buf):
                args = parser.parse_args(["drag", "--display", "agent", "--from-pct", "0.5,0.8", "--to-pct", "0.5,0.2"])
                rc = handle_driving_cli(args, adb)
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["from"], [540, 1536])
            self.assertEqual(payload["to"], [540, 384])

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                args2 = parser.parse_args(["key", "KEYCODE_HOME", "--display", "active"])
                rc2 = handle_driving_cli(args2, adb)
            self.assertEqual(rc2, 0)
            self.assertIn(("input", "-d", "0", "keyevent", "KEYCODE_HOME"), adb.calls)

    def test_runner_run_step_xy_pct_tap_drag_and_am_error(self):
        from tests.test_replay import FakeBackend

        backend = FakeBackend()
        # Use 1080x1920 agent display so xy/pct coordinates test cleanly
        def inv():
            return [FOLD_INNER, AGENT_DISPLAY]

        backend.inventory = inv  # type: ignore[method-assign]
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / "runs"
            reg = Registry(runs_dir, "pixel-10-pro-fold")
            runner = Runner(backend, reg, runs_dir, capture_human=False)
            runner.open_session(["com.ex.app"], "drive-test")
            writer = RunWriter(
                runs_dir=runs_dir, run_id="run-drive", kind="replay",
                device=backend.props(), trail_path_src=None, trail_name="drive-test",
                step_count=4, source_run_id=None, displays=inv(),
                session=runner.session_record.to_json(), command="replay",
            )
            writer.begin()

            # 1. tap pct:0.5,0.25 -> (540, 480)
            s1 = Step("tap pct", "agent", {"kind": "tap", "pct": [0.5, 0.25]}, None)
            d1, _ = runner.run_step(0, s1, writer)
            self.assertEqual(d1["result"]["status"], "ok")
            self.assertEqual(d1["action"]["detail"]["x"], 540)
            self.assertEqual(d1["action"]["detail"]["y"], 480)

            # 2. tap xy out-of-bounds -> error
            s2 = Step("tap oob", "agent", {"kind": "tap", "xy": [5000, 100]}, None)
            d2, _ = runner.run_step(1, s2, writer)
            self.assertEqual(d2["result"]["status"], "error")
            self.assertIn("out of bounds", d2["result"]["message"])

            # 3. drag from_pct -> to_pct
            s3 = Step("drag pct", "agent", {"kind": "drag", "from_pct": [0.5, 0.8], "to_pct": [0.5, 0.2], "duration_ms": 600}, None)
            d3, _ = runner.run_step(2, s3, writer)
            self.assertEqual(d3["result"]["status"], "ok")
            self.assertIn(("input", "-d", "98", "swipe", "540", "1536", "540", "384", "600"), backend.shell_calls)

            # 4. launch with SecurityException diagnostic via parse_am_start_error
            def fail_shell(*args, timeout=15):
                backend.shell_calls.append(tuple(args))
                if args and args[0] == "am" and len(args) > 1 and args[1] == "start":
                    return "java.lang.SecurityException: Permission Denial: not exported"
                return ""

            backend.shell = fail_shell  # type: ignore[method-assign]
            s4 = Step("launch sec", "agent", {"kind": "launch", "package": "com.ex.app", "activity": ".Sec", "extras": {"a": True}}, None)
            d4, _ = runner.run_step(3, s4, writer)
            self.assertEqual(d4["result"]["status"], "error")
            self.assertIn("SecurityException", d4["result"]["message"])
            runner.close_session()

    def test_main_cli_wiring_tap_xy_pct_and_uiautomator_fallback(self):
        from phonelab.__main__ import build_parser, main
        from tests.test_uiautomator import SAMPLE_XML

        p = build_parser()
        # Ensure all new subcommands parse cleanly
        for argv in (
            ["capture", "--display", "active", "--json"],
            ["record", "--duration", "5", "--json"],
            ["ssim", "a.png", "b.png", "--min-ssim", "0.9"],
            ["drag", "10", "20", "30", "40"],
            ["swipe", "--from-pct", "0.5,0.8", "--to-pct", "0.5,0.2"],
            ["key", "KEYCODE_BACK"],
            ["launch", "com.example.app"],
            ["dismiss-modals"],
            ["stage-driver", "libfoo.so"],
            ["check-maps", "com.example.app", "libfoo"],
            ["verify-apk", "com.example.app"],
            ["tap", "--xy", "100,200"],
            ["tap", "0", "--pct", "0.5,0.5"],
            ["tree", "0", "--fallback-uiautomator"],
            ["marks", "0", "--no-fallback"],
        ):
            parsed = p.parse_args(argv)
            self.assertEqual(parsed.command, argv[0])

        class MockAdb:
            def __init__(self, *a, **kw):
                self.serial = "FAKE"
                self.model = "Pixel 10 Pro Fold"
                self.tag = "pixel-10-pro-fold"
                self.calls = []

            def resolve(self):
                return self

            def redact(self, text: str) -> str:
                return text

            def shell(self, *args, timeout=15):
                self.calls.append(tuple(args))
                if args and args[0] == "uiautomator":
                    return "UI hierchary dumped to: /data/local/tmp/phonelab_a11y.xml\n"
                if args and args[0] == "cat":
                    return SAMPLE_XML
                return ""

        mock_adb = MockAdb()
        with (
            patch("phonelab.__main__.Adb", return_value=mock_adb),
            patch("phonelab.__main__.inventory", return_value=[FOLD_COVER_OFF, FOLD_INNER, AGENT_DISPLAY]),
        ):
            # 1. tap --pct on active foldable display
            out = io.StringIO()
            with redirect_stdout(out):
                rc = main(["tap", "--pct", "0.5,0.5"])
            self.assertEqual(rc, 0)
            self.assertIn(("input", "-d", "0", "tap", "1038", "1076"), mock_adb.calls)

            # 2. tree auto-fallback when treedump.jar is missing
            out2 = io.StringIO()
            with (
                patch("phonelab.__main__._resolve_treedump_jar", return_value=None),
                redirect_stdout(out2),
            ):
                rc2 = main(["tree", "0"])
            self.assertEqual(rc2, 0)
            tree_doc = json.loads(out2.getvalue())
            self.assertEqual(tree_doc["source"], "uiautomator")
            self.assertTrue(tree_doc["ok"])

            # 3. tree --no-fallback fails with exit 2 when treedump.jar is missing
            with patch("phonelab.__main__._resolve_treedump_jar", return_value=None):
                rc3 = main(["tree", "0", "--no-fallback"])
            self.assertEqual(rc3, 2)

    def test_adb_backend_without_redact_and_parent_json_guard(self):
        from phonelab.adb import AdbError
        from phonelab.staging import register_staging_cli

        # C2: AdbBackend has .adb.redact but no .redact; AdbError in drag_xy must not raise AttributeError
        class InnerAdb:
            def redact(self, text: str) -> str:
                return text.replace("RAW_SER", "<serial>")

        class BackendLike:
            def __init__(self) -> None:
                self.adb = InnerAdb()

            def shell(self, *args: str, timeout: float = 15) -> str:
                raise AdbError("adb shell input failed on RAW_SER")

        with self.assertRaises(DriveError) as ctx:
            drag_xy(BackendLike(), 10, 20, 30, 40, logical_id=0)
        self.assertIn("<serial>", str(ctx.exception))
        self.assertNotIn("RAW_SER", str(ctx.exception))

        # C1: registering driving and staging CLIs when device_parent already defines --json
        parser = argparse.ArgumentParser(prog="phonelab")
        sub = parser.add_subparsers(dest="command", required=True)
        dev_with_json = argparse.ArgumentParser(add_help=False)
        dev_with_json.add_argument("--json", action="store_true")
        register_driving_cli(sub, dev_with_json)
        register_staging_cli(sub, dev_with_json)
        parsed = parser.parse_args(["drag", "10", "20", "30", "40", "--json"])
        self.assertTrue(parsed.json)


if __name__ == "__main__":
    unittest.main()
