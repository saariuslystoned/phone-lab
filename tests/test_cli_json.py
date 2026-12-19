"""CLI parser, subcommand, device_guard enforcement, and --json output tests."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from phonelab.__main__ import build_parser, main
from phonelab.adb import Adb, AdbError
from phonelab.devices import DeviceRecord
from phonelab.displays import Display
from phonelab.lock import acquire_lock, lock_status

SYNTH_SER = "SYNTHSERIAL123"
SYNTH_WIFI = "192.0.2.88:5555"


def _resolved_adb() -> Adb:
    adb = Adb(serial=SYNTH_SER, model="Pixel 10 Pro Fold")
    adb.tag = "pixel-10-pro-fold"
    adb.kind = "physical"
    adb.transport = "usb"
    adb.device_codename = "lab-alpha"
    adb.hardware_id = "abcd1234"
    adb._known_serials = {SYNTH_SER, SYNTH_WIFI}
    adb.shell = lambda *args, timeout=15: ""
    return adb


class ParserFlagsTests(unittest.TestCase):
    def test_shared_device_flags_present_on_subcommands(self):
        p = build_parser()
        for argv in (
            ["devices", "--wireless", "--json"],
            ["connect", SYNTH_WIFI, "--json"],
            ["lock", "status", "--device", "lab-alpha", "--lock-dir", "/tmp/l", "--json"],
            ["tap", "0", "#1", "--device", "lab-alpha", "--wireless", "--lock-owner", "a", "--lock-dir", "/tmp/l", "--no-lock", "--json"],
            ["inventory", "--device", "lab-alpha", "--wireless", "--json"],
            ["cua", "demo", "--driver", "/bin/true", "--lock-owner", "a", "--no-lock", "--json"],
            ["trail", "record", "-", "--name", "t", "--driver", "/bin/true", "--treedump-jar", "/tmp/t.jar", "--lock-owner", "a", "--json"],
            ["trail", "replay", "t.json", "--driver", "/bin/true", "--treedump-jar", "/tmp/t.jar", "--no-lock", "--json"],
        ):
            args = p.parse_args(argv)
            self.assertTrue(hasattr(args, "device"))
            self.assertTrue(hasattr(args, "wireless"))
            self.assertTrue(hasattr(args, "json"))
            self.assertTrue(hasattr(args, "lock_owner"))
            self.assertTrue(hasattr(args, "lock_dir"))
            self.assertTrue(hasattr(args, "no_lock"))


class CliSubcommandsJsonTests(unittest.TestCase):
    def test_devices_json_never_exposes_serials(self):
        rec = DeviceRecord(
            model="Pixel 10 Pro Fold",
            kind="physical",
            transport="usb",
            codename="lab-alpha",
            product="lab-alpha",
            tag="pixel-10-pro-fold",
            hardware_id="abcd1234",
            transports=("usb", "wireless"),
            serial=SYNTH_SER,
            alternate_serials=(SYNTH_WIFI,),
        )
        out = io.StringIO()
        with mock.patch("phonelab.__main__.list_devices", return_value=[rec]):
            with contextlib.redirect_stdout(out):
                rc = main(["devices", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["devices"][0]["hardware_id"], "abcd1234")
        self.assertNotIn(SYNTH_SER, out.getvalue())
        self.assertNotIn(SYNTH_WIFI, out.getvalue())

    def test_devices_pool_includes_lock_state_and_host_and_lock_fallback(self):
        rec_ssh = DeviceRecord(
            model="Synth XL",
            kind="physical",
            transport="ssh",
            codename="phone-linux",
            product="phone-linux",
            tag="synth-xl",
            hardware_id="11223344",
            lock_key="phone-linux",
            host="workstation-a",
            mode="ssh",
            online=True,
            transports=("ssh",),
        )
        with tempfile.TemporaryDirectory() as tmp:
            acquire_lock("phone-linux", owner="linux-ci", lock_dir=tmp, workload="kernel")
            out = io.StringIO()
            with mock.patch("phonelab.__main__.list_devices", return_value=[rec_ssh]):
                with contextlib.redirect_stdout(out):
                    rc = main(["devices", "--pool", "--lock-dir", tmp, "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["count"], 1)
            item = payload["devices"][0]
            self.assertEqual(item["host"], "workstation-a")
            self.assertEqual(item["mode"], "ssh")
            self.assertTrue(item["locked"])
            self.assertEqual(item["lock_owner"], "linux-ci")
            self.assertEqual(item["workload"], "kernel")

            cfg_path = Path(tmp) / "pool.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "host": "workstation-a",
                        "devices": [
                            {
                                "alias": "phone-linux",
                                "mode": "ssh",
                                "ssh_target": "root@192.0.2.99",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            st_out = io.StringIO()
            with mock.patch("phonelab.__main__._resolve_adb", side_effect=AdbError("no adb")), \
                 contextlib.redirect_stdout(st_out):
                rc = main(["lock", "status", "--device", "phone-linux", "--pool-config", str(cfg_path), "--lock-dir", tmp, "--json"])
            self.assertEqual(rc, 0)
            st = json.loads(st_out.getvalue())
            self.assertEqual(st["device"], "phone-linux")
            self.assertEqual(st["host"], "workstation-a")
            self.assertTrue(st["locked"])
            self.assertNotIn("192.0.2.99", st_out.getvalue())

    def test_connect_json_redacts_targets(self):
        out = io.StringIO()
        with mock.patch("phonelab.__main__.connect_wireless", return_value={"ok": True, "target": "<serial>", "message": "connected to <serial>"}):
            with contextlib.redirect_stdout(out):
                rc = main(["connect", SYNTH_WIFI, "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertNotIn(SYNTH_WIFI, out.getvalue())

    def test_lock_subcommands_json_and_exit_4(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = main(["lock", "acquire", "--device-key", "pixel-10-pro-fold", "--owner", "alpha", "--lock-dir", tmp, "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue())["lock"]["owner"], "alpha")

            err_out = io.StringIO()
            with contextlib.redirect_stdout(err_out):
                rc = main(["lock", "acquire", "--device-key", "pixel-10-pro-fold", "--owner", "beta", "--lock-dir", tmp, "--json"])
            self.assertEqual(rc, 4)
            err_payload = json.loads(err_out.getvalue())
            self.assertFalse(err_payload["ok"])
            self.assertEqual(err_payload["exit_code"], 4)

            st_out = io.StringIO()
            with contextlib.redirect_stdout(st_out):
                rc = main(["lock", "status", "--device-key", "pixel-10-pro-fold", "--lock-dir", tmp, "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(st_out.getvalue())["locked"])

            # Smoky lock interoperability: adb_serial in lock JSON is redacted even without adb
            secret_serial = "SYNTHSMOKY12345"
            (Path(tmp) / "lab-linux.json").write_text(
                json.dumps(
                    {
                        "schema": "smoky.device-lock.v1",
                        "device": "lab-linux",
                        "owner": "lab",
                        "adb_serial": secret_serial,
                        "expires_at": "2099-01-01T00:00:00Z",
                    }
                )
            )
            linux_out = io.StringIO()
            with contextlib.redirect_stdout(linux_out):
                rc = main(["lock", "status", "--device-key", "lab-linux", "--lock-dir", tmp, "--json"])
            self.assertEqual(rc, 0)
            self.assertNotIn(secret_serial, linux_out.getvalue())
            self.assertEqual(json.loads(linux_out.getvalue())["lock"]["adb_serial"], "<serial>")

            rel_out = io.StringIO()
            with contextlib.redirect_stdout(rel_out):
                rc = main(["lock", "release", "--device-key", "pixel-10-pro-fold", "--owner", "alpha", "--lock-dir", tmp, "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(rel_out.getvalue())["released"])

    def test_inventory_json_envelope_and_default_list(self):
        adb = _resolved_adb()
        disp = Display("0", "local:0", "Built-in", "physical", 0, 1080, 1920, "ON", None, 60, "human")
        with mock.patch("phonelab.__main__._resolve_adb", return_value=adb), mock.patch("phonelab.__main__.inventory", return_value=[disp]):
            out_default = io.StringIO()
            with contextlib.redirect_stdout(out_default):
                rc1 = main(["inventory"])
            self.assertEqual(rc1, 0)
            self.assertIsInstance(json.loads(out_default.getvalue()), list)

            out_json = io.StringIO()
            with contextlib.redirect_stdout(out_json):
                rc2 = main(["inventory", "--json"])
            self.assertEqual(rc2, 0)
            data = json.loads(out_json.getvalue())
            self.assertTrue(data["ok"])
            self.assertEqual(data["device"], "pixel-10-pro-fold")
            self.assertEqual(len(data["displays"]), 1)

    def test_busy_ui_requires_matching_live_lease_and_still_blocks_compute(self):
        adb = _resolved_adb()
        disp = Display("0", "local:0", "Built-in", "physical", 0, 1080, 1920, "ON", None, 60, "human")
        processes = "u0_a1 42 S com.winlator.cmod\n"
        adb.shell = mock.Mock(side_effect=lambda *args, **kw: processes if args == ("ps", "-A") else "")
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch("phonelab.__main__._resolve_adb", return_value=adb),
            mock.patch("phonelab.__main__.inventory", return_value=[disp]),
            mock.patch("phonelab.driving.inventory", return_value=[disp]),
        ):
            def run(*argv):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = main([*argv, "--lock-dir", tmp, "--json"])
                return rc, json.loads(out.getvalue()).get("reason")

            tap = ("tap", "--xy", "10,20")
            self.assertEqual(run(*tap, "--lock-owner", "driver"), (4, "busy"))
            lease = acquire_lock("lab-alpha", owner="driver", lock_dir=tmp)
            self.assertEqual(run(*tap), (4, "locked"))
            self.assertEqual(run(*tap, "--lock-owner", "other"), (4, "locked"))
            self.assertEqual(run(*tap, "--lock-owner", "driver"), (0, None))
            self.assertEqual(run("key", "4", "--lock-owner", "driver"), (0, None))
            self.assertEqual(run("stage-driver", "libtest.so", "--lock-owner", "driver"), (4, "busy"))
            processes += "shell 43 R llama-bench\n"
            self.assertEqual(run(*tap, "--lock-owner", "driver"), (4, "busy"))
            self.assertEqual(lock_status("lab-alpha", lock_dir=tmp)["lock"]["lease_id"], lease["lease_id"])
            inputs = [c.args for c in adb.shell.call_args_list if c.args[0] == "input"]
            self.assertEqual(inputs, [("input", "-d", "0", "tap", "10", "20"), ("input", "-d", "0", "keyevent", "4")])

    def test_mutating_commands_enforce_guard_and_allow_no_lock(self):
        adb = _resolved_adb()
        with tempfile.TemporaryDirectory() as tmp:
            acquire_lock("lab-alpha", owner="other-agent", lock_dir=tmp)

            # 1. tap blocked (exit 4) when locked (even with --device-tag), allowed with --no-lock
            out = io.StringIO()
            with (
                mock.patch("phonelab.__main__._resolve_adb", return_value=adb),
                mock.patch("phonelab.__main__._resolve_treedump_jar", return_value=Path("/tmp/treedump.jar")),
                mock.patch("phonelab.tree.TreeDumper") as td_cls,
                contextlib.redirect_stdout(out),
            ):
                rc = main(["tap", "0", "#1", "--lock-dir", tmp, "--json"])
            self.assertEqual(rc, 4)
            self.assertEqual(json.loads(out.getvalue())["exit_code"], 4)
            td_cls.return_value.start.assert_not_called()

            # --device-tag must NOT bypass lock key on cua demo / trail
            out_tag = io.StringIO()
            with (
                mock.patch("phonelab.__main__._resolve_adb", return_value=adb),
                mock.patch("phonelab.cua.demo", return_value=0) as demo_mock,
                contextlib.redirect_stdout(out_tag),
            ):
                rc = main(["cua", "demo", "--driver", "/tmp/cua", "--device-tag", "custom-tag", "--lock-dir", tmp, "--json"])
            self.assertEqual(rc, 4)
            demo_mock.assert_not_called()

            out_nolock = io.StringIO()
            with (
                mock.patch("phonelab.__main__._resolve_adb", return_value=adb),
                mock.patch("phonelab.__main__._resolve_treedump_jar", return_value=Path("/tmp/treedump.jar")),
                mock.patch("phonelab.tree.TreeDumper"),
                mock.patch("phonelab.__main__.run_tap", return_value=(0, {"ok": True, "target": "#1"})),
                contextlib.redirect_stdout(out_nolock),
            ):
                rc = main(["tap", "0", "#1", "--lock-dir", tmp, "--no-lock", "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out_nolock.getvalue())["ok"])

            # 2. cua demo blocked (exit 4), allowed with --no-lock and emits clean JSON
            out_cua = io.StringIO()
            with (
                mock.patch("phonelab.__main__._resolve_adb", return_value=adb),
                mock.patch("phonelab.cua.demo", return_value=0) as demo_mock,
                contextlib.redirect_stdout(out_cua),
            ):
                rc = main(["cua", "demo", "--driver", "/tmp/cua", "--lock-dir", tmp, "--json"])
            self.assertEqual(rc, 4)
            demo_mock.assert_not_called()

            out_cua_ok = io.StringIO()
            with (
                mock.patch("phonelab.__main__._resolve_adb", return_value=adb),
                mock.patch("phonelab.cua.demo", return_value=0),
                contextlib.redirect_stdout(out_cua_ok),
            ):
                rc = main(["cua", "demo", "--driver", "/tmp/cua", "--lock-dir", tmp, "--no-lock", "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out_cua_ok.getvalue())["ok"])

            # 3. trail record & replay blocked (exit 4), allowed with --no-lock and emit clean JSON
            trail_file = Path(tmp) / "t.json"
            trail_file.write_text("{}")
            script_file = Path(tmp) / "s.txt"
            script_file.write_text("launch ai.cua.fixture.notes\n")

            for sub_argv in (
                ["trail", "record", str(script_file), "--name", "demo", "--driver", "/tmp/cua", "--treedump-jar", "/tmp/t.jar", "--lock-dir", tmp, "--json"],
                ["trail", "replay", str(trail_file), "--driver", "/tmp/cua", "--treedump-jar", "/tmp/t.jar", "--lock-dir", tmp, "--json"],
            ):
                blocked_out = io.StringIO()
                with (
                    mock.patch("phonelab.__main__._resolve_adb", return_value=adb),
                    mock.patch("phonelab.replay.record", return_value=0),
                    mock.patch("phonelab.replay.replay", return_value=0),
                    contextlib.redirect_stdout(blocked_out),
                ):
                    rc = main(sub_argv)
                self.assertEqual(rc, 4)
                self.assertEqual(json.loads(blocked_out.getvalue())["exit_code"], 4)

                ok_out = io.StringIO()
                with (
                    mock.patch("phonelab.__main__._resolve_adb", return_value=adb),
                    mock.patch("phonelab.replay.record", return_value=0),
                    mock.patch("phonelab.replay.replay", return_value=0),
                    contextlib.redirect_stdout(ok_out),
                ):
                    rc = main(sub_argv + ["--no-lock"])
                self.assertEqual(rc, 0)
                self.assertTrue(json.loads(ok_out.getvalue())["ok"])

            # Ensure the foreign lock is still intact
            self.assertTrue(lock_status("lab-alpha", lock_dir=tmp)["locked"])


class AppControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.adb = _resolved_adb()
        self.adb._run = mock.Mock(side_effect=AssertionError("unexpected transfer"))
        self.busy = "u0_a1 42 S com.example.winlator\n"
        self.help = "  keyevent [--longpress|--duration <ms>] <keycode>\n"
        self.ps = " PID NAME\n  1 init\n  12 com.example.winlator2\n"
        self.adb.shell = mock.Mock(side_effect=self.shell)
        self.enterContext(mock.patch("phonelab.__main__._resolve_adb", return_value=self.adb))
        disp = Display("0", "local:0", "Built-in", "physical", 0, 1080, 1920, "ON", None, 60, "human")
        for module in ("phonelab.__main__", "phonelab.driving"):
            self.enterContext(mock.patch(f"{module}.inventory", return_value=[disp]))

    def shell(self, *args, **kwargs):
        return {("ps", "-A"): self.busy, ("input", "help"): self.help,
                ("ps", "-A", "-o", "PID,NAME"): self.ps}.get(args, "")

    def cli(self, *args, status=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = main([*args, "--lock-dir", self.tmp, "--json"])
        self.assertEqual(rc, status, out.getvalue())
        self.assertNotIn(SYNTH_SER, out.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result["ok"], rc == 0)
        return result

    def test_busy_input_and_stop_require_existing_matching_lease(self):
        commands = [("tap", "--xy", "1,2"), ("swipe", "1", "2", "3", "4"), ("key", "4"),
                    ("double-tap", "10", "20"), ("key", "KEYCODE_A", "--hold-ms", "750"),
                    ("force-stop", "com.example.winlator")]
        files = [("pull", "/sdcard/file", "copy"), ("rm-staged", "/sdcard/Download/file")]
        for cmd in commands + files:
            self.assertEqual(self.cli(*cmd, "--owner", "pilot", status=4)["reason"], "busy")
        self.assertFalse(lock_status("lab-alpha", lock_dir=self.tmp)["locked"])
        lease = acquire_lock("lab-alpha", owner="pilot", lock_dir=self.tmp)
        for cmd in commands + files:
            self.assertEqual(self.cli(*cmd, "--owner", "other", status=4)["reason"], "locked")
            self.assertEqual(self.cli(*cmd, status=4)["reason"], "locked")
        self.assertTrue(all(c.args == ("ps", "-A") for c in self.adb.shell.call_args_list))
        for cmd in commands:
            self.assertEqual(self.cli(*cmd, "--owner", "pilot")["action"], cmd[0])
        self.busy += "shell 78 R llama-server\n"
        for cmd in commands:
            self.assertEqual(self.cli(*cmd, "--owner", "pilot", status=4)["reason"], "busy")
        self.assertEqual(lock_status("lab-alpha", lock_dir=self.tmp)["lock"]["lease_id"], lease["lease_id"])

    def test_failed_busy_probe_does_not_send_input(self):
        self.adb.shell.side_effect = AdbError(f"probe failed on {SYNTH_SER}")
        self.assertEqual(self.cli("double-tap", "1", "2", status=4)["reason"], "busy_check_failed")
        self.adb.shell.assert_called_once_with("ps", "-A")

    def test_double_tap_uses_one_device_shell_and_checks_coordinates(self):
        acquire_lock("lab-alpha", owner="pilot", lock_dir=self.tmp)
        for interval, opts in ((80, []), (125, ["--interval-ms", "125"])):
            result = self.cli("double-tap", "10", "20", "--lock-owner", "pilot", *opts)
            self.assertEqual(result["interval_ms"], interval)
            tap = ("input", "-d", "0", "tap", "10", "20")
            self.assertEqual(self.adb.shell.call_args.args,
                             (*tap, "&&", "sleep", f"{interval / 1000:.3f}", "&&", *tap))
        self.adb.shell.reset_mock()
        for args in (("1080", "0"), ("1", "2", "--interval-ms", "-1")):
            self.cli("double-tap", *args, "--owner", "pilot", status=1)
        self.assertTrue(all(c.args == ("ps", "-A") for c in self.adb.shell.call_args_list))

    def test_timed_key_requires_duration_support_and_valid_arguments(self):
        self.busy = ""
        result = self.cli("key", "KEYCODE_A", "--hold-ms", "20000")
        self.assertEqual(result["hold_ms"], 20000)
        self.adb.shell.assert_called_with("input", "-d", "0", "keyevent", "--duration", "20000", "KEYCODE_A", timeout=35)
        self.adb.shell.reset_mock()
        self.help = "keyevent [--longpress] <key>\nswipe --duration"
        self.assertIn("--duration", self.cli("key", "4", "--hold-ms", "100", status=1)["error"])
        for key, duration in (("4", "0"), ("4", "-1"), ("4", "60001"), ("A;id", "1")):
            self.cli("key", key, "--hold-ms", duration, status=1)
        self.assertFalse(any("keyevent" in c.args for c in self.adb.shell.call_args_list))

    def test_force_stop_checks_package_and_process_list(self):
        self.busy = ""
        pkg = "com.example.winlator"
        self.cli("force-stop", pkg + ";id", status=1)
        self.adb.shell.assert_called_once_with("ps", "-A")
        self.assertEqual(self.cli("force-stop", pkg)["pids"], [])
        self.assertEqual(self.adb.shell.call_args_list[-2].args, ("am", "force-stop", pkg))
        for self.ps in ("", "PID NAME", "bad data", "PID NAME\n? init", f"PID NAME\n42 {pkg}", f"PID NAME\n54 {pkg}:svc"):
            self.cli("force-stop", pkg, status=1)
        self.adb.shell.side_effect = ["", "", AdbError("ps failed")]
        self.assertIn("ps failed", self.cli("force-stop", pkg, status=1)["error"])


if __name__ == "__main__":
    unittest.main()
