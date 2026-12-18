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
from phonelab.adb import Adb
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
    adb.device_codename = "rango"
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
            ["lock", "status", "--device", "rango", "--lock-dir", "/tmp/l", "--json"],
            ["tap", "0", "#1", "--device", "rango", "--wireless", "--lock-owner", "a", "--lock-dir", "/tmp/l", "--no-lock", "--json"],
            ["inventory", "--device", "rango", "--wireless", "--json"],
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
            codename="rango",
            product="rango",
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
            (Path(tmp) / "kodiak.json").write_text(
                json.dumps(
                    {
                        "schema": "smoky.device-lock.v1",
                        "device": "kodiak",
                        "owner": "lab",
                        "adb_serial": secret_serial,
                        "expires_at": "2099-01-01T00:00:00Z",
                    }
                )
            )
            kodiak_out = io.StringIO()
            with contextlib.redirect_stdout(kodiak_out):
                rc = main(["lock", "status", "--device-key", "kodiak", "--lock-dir", tmp, "--json"])
            self.assertEqual(rc, 0)
            self.assertNotIn(secret_serial, kodiak_out.getvalue())
            self.assertEqual(json.loads(kodiak_out.getvalue())["lock"]["adb_serial"], "<serial>")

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
            lease = acquire_lock("rango", owner="driver", lock_dir=tmp)
            self.assertEqual(run(*tap), (4, "locked"))
            self.assertEqual(run(*tap, "--lock-owner", "other"), (4, "locked"))
            self.assertEqual(run(*tap, "--lock-owner", "driver"), (0, None))
            self.assertEqual(run("key", "4", "--lock-owner", "driver"), (0, None))
            self.assertEqual(run("stage-driver", "libtest.so", "--lock-owner", "driver"), (4, "busy"))
            processes += "shell 43 R llama-bench\n"
            self.assertEqual(run(*tap, "--lock-owner", "driver"), (4, "busy"))
            self.assertEqual(lock_status("rango", lock_dir=tmp)["lock"]["lease_id"], lease["lease_id"])
            inputs = [c.args for c in adb.shell.call_args_list if c.args[0] == "input"]
            self.assertEqual(inputs, [("input", "-d", "0", "tap", "10", "20"), ("input", "-d", "0", "keyevent", "4")])

    def test_mutating_commands_enforce_guard_and_allow_no_lock(self):
        adb = _resolved_adb()
        with tempfile.TemporaryDirectory() as tmp:
            acquire_lock("rango", owner="other-agent", lock_dir=tmp)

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
            self.assertTrue(lock_status("rango", lock_dir=tmp)["locked"])


if __name__ == "__main__":
    unittest.main()
