"""Unit tests for typed CLI registry, order-independent globals, diagnostics, and invocation metrics."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from phonelab.__main__ import build_parser, main
from phonelab.devices import DeviceRecord
from phonelab.registry import (
    EXIT_CODES,
    INVOCATION_SCHEMA,
    OWNER_HANDOFF_EXIT_CODE,
    REGISTRY_SCHEMA,
    RESULT_ENVELOPE_SCHEMA,
    TYPED_SPECS_BY_PATH,
    CliParseError,
    build_describe_payload,
    build_registry,
    parse_cli,
    resolve_metrics_path,
    verify_typed_spec_parity,
)

SYNTH_SER = "SYNTH_TEST_SERIAL_01"
SYNTH_SER_2 = "SYNTH_TEST_SERIAL_02"
SYNTH_SECRET = "SECRET_TOKEN_MOCK_99"


def _run_main(argv: list[str], *, env_overrides: dict[str, str] | None = None) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    patch_env = mock.patch.dict(os.environ, env_overrides, clear=False) if env_overrides is not None else contextlib.nullcontext()
    with patch_env, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = main(argv)
    return rc, out.getvalue(), err.getvalue()


class RegistryDescribeTests(unittest.TestCase):
    def test_typed_specs_match_live_parser_parity(self):
        parser = build_parser(raise_on_error=True)
        errors = verify_typed_spec_parity(parser)
        self.assertEqual(errors, [])

    def test_typed_specs_cover_lock_and_top_ten_commands(self):
        expected = {
            ("lock", "status"),
            ("lock", "acquire"),
            ("lock", "renew"),
            ("lock", "release"),
            ("lock", "reconcile"),
            ("devices",),
            ("inventory",),
            ("capture",),
            ("record",),
            ("tap",),
            ("swipe",),
            ("key",),
            ("tree",),
            ("pull",),
            ("check-maps",),
        }
        self.assertTrue(expected.issubset(set(TYPED_SPECS_BY_PATH)))

    def test_describe_json_covers_all_commands_and_reserved_exit_20(self):
        rc, out, err = _run_main(["--describe"])
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["schema"], REGISTRY_SCHEMA)
        self.assertEqual(payload["result_schema"], RESULT_ENVELOPE_SCHEMA)
        self.assertEqual(payload["invocation_schema"], INVOCATION_SCHEMA)
        self.assertEqual(payload["reserved_exit_codes"]["owner_handoff"], 20)
        self.assertEqual(OWNER_HANDOFF_EXIT_CODE, 20)
        self.assertIn("20", payload["exit_codes"])
        self.assertEqual(payload["exit_codes"], EXIT_CODES)

        parser = build_parser()
        reg = build_registry(parser)
        described_names = {entry["command"] for entry in payload["commands"]}
        expected_names = {spec.name for spec in reg.values()}
        self.assertEqual(described_names, expected_names)
        self.assertEqual(payload["command_count"], len(expected_names))
        self.assertEqual(payload["typed_count"] + payload["compat_count"], len(expected_names))

        # Ensure PR #27-#29 telemetry commands are included in --describe
        for cmd in ("telemetry", "telemetry run", "telemetry watch", "telemetry stamp", "telemetry view"):
            self.assertIn(cmd, described_names)

        # Ensure telemetry host-only commands are marked requires_device=False
        by_name = {entry["command"]: entry for entry in payload["commands"]}
        self.assertFalse(by_name["telemetry stamp"]["requires_device"])
        self.assertEqual(by_name["telemetry stamp"]["evidence_class"], "host_only")
        self.assertFalse(by_name["telemetry view"]["requires_device"])
        self.assertEqual(by_name["telemetry view"]["evidence_class"], "host_only")

    def test_describe_with_json_flag_emits_same_schema(self):
        rc1, out1, _ = _run_main(["--describe"])
        rc2, out2, _ = _run_main(["--json", "--describe"])
        self.assertEqual((rc1, rc2), (0, 0))
        self.assertEqual(json.loads(out1), json.loads(out2))

    def test_describe_payload_has_no_duplicate_command_names(self):
        payload = build_describe_payload(build_parser())
        names = [c["command"] for c in payload["commands"]]
        self.assertEqual(len(names), len(set(names)))


class GlobalFlagsOrderIndependenceTests(unittest.TestCase):
    def setUp(self):
        self.parser = build_parser(raise_on_error=True)

    def test_global_flags_accepted_before_between_and_after_subcommands(self):
        permutations = (
            ["--device", "lab-alpha", "--owner", "agent-a", "--json", "lock", "status"],
            ["lock", "--device", "lab-alpha", "--owner", "agent-a", "status", "--json"],
            ["lock", "status", "--device", "lab-alpha", "--owner", "agent-a", "--json"],
            ["--device=lab-alpha", "lock", "--lock-owner=agent-a", "status", "--json"],
        )
        for argv in permutations:
            args, flags, path = parse_cli(self.parser, argv)
            self.assertEqual(path, ("lock", "status"))
            self.assertEqual(args.device, "lab-alpha")
            self.assertEqual(args.lock_owner, "agent-a")
            self.assertTrue(args.json)
            self.assertTrue(flags.json)

    def test_global_flags_with_telemetry_subcommands_and_host_only_json(self):
        for argv in (
            ["--json", "--device", "lab-alpha", "telemetry", "run", "--duration", "5"],
            ["telemetry", "--device", "lab-alpha", "run", "--duration", "5", "--json"],
            ["telemetry", "run", "--duration", "5", "--device", "lab-alpha", "--json"],
        ):
            args, _, path = parse_cli(self.parser, argv)
            self.assertEqual(path, ("telemetry", "run"))
            self.assertEqual(args.device, "lab-alpha")
            self.assertTrue(args.json)
            self.assertEqual(args.duration, 5.0)

        for argv in (
            ["--json", "telemetry", "stamp", "--timeline", "t.jsonl", "--frames-dir", "f", "--out", "o"],
            ["telemetry", "--json", "stamp", "--timeline", "t.jsonl", "--frames-dir", "f", "--out", "o"],
            ["telemetry", "stamp", "--timeline", "t.jsonl", "--frames-dir", "f", "--out", "o", "--json"],
        ):
            args, _, path = parse_cli(self.parser, argv)
            self.assertEqual(path, ("telemetry", "stamp"))
            self.assertTrue(args.json)

    def test_identical_duplicate_global_flags_allowed(self):
        args, _, path = parse_cli(
            self.parser,
            ["--device", "lab-alpha", "--owner", "a", "--json", "lock", "status", "--device", "lab-alpha", "--lock-owner", "a", "--json"],
        )
        self.assertEqual(path, ("lock", "status"))
        self.assertEqual(args.device, "lab-alpha")
        self.assertEqual(args.lock_owner, "a")
        self.assertTrue(args.json)

    def test_conflicting_selectors_and_duplicate_flags_rejected_without_serial_leak(self):
        cases = (
            (["--serial", SYNTH_SER, "--device", "lab-alpha", "devices", "--json"], "conflicting_selectors"),
            (["--serial", SYNTH_SER, "--model", "Pixel 10", "devices", "--json"], "conflicting_selectors"),
            (["--device", "lab-alpha", "--model", "Pixel 10", "devices", "--json"], "conflicting_selectors"),
            (["--serial", SYNTH_SER, "devices", "--serial", SYNTH_SER_2, "--json"], "conflicting_selectors"),
            (["--device", "lab-alpha", "devices", "--device", "lab-beta", "--json"], "conflicting_selectors"),
            (["--owner", "a", "lock", "status", "--lock-owner", "b", "--json"], "conflicting_flags"),
        )
        for argv, expected_reason in cases:
            rc, out, _ = _run_main(argv)
            self.assertEqual(rc, 2, argv)
            self.assertNotIn(SYNTH_SER, out)
            self.assertNotIn(SYNTH_SER_2, out)
            payload = json.loads(out)
            self.assertEqual(payload["schema"], RESULT_ENVELOPE_SCHEMA)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["exit_code"], 2)
            self.assertEqual(payload["reason"], expected_reason)
            self.assertFalse(payload["retryable"])
            self.assertIn("next_action", payload)

    def test_child_args_after_double_dash_preserved_verbatim(self):
        args, _, path = parse_cli(
            self.parser,
            ["--device", "lab-alpha", "bench", "--", "sh", "-c", "echo --serial fake --device other --json --owner root"],
        )
        self.assertEqual(path, ("bench",))
        self.assertEqual(args.device, "lab-alpha")
        self.assertFalse(args.json)
        self.assertEqual(args.bench_cmd, ["--", "sh", "-c", "echo --serial fake --device other --json --owner root"])

        args2, _, path2 = parse_cli(
            self.parser,
            ["--json", "faults", "wrap", "--serial", SYNTH_SER, "--", "mytool", "--serial", "child-val", "--json", "--device", "child-dev"],
        )
        self.assertEqual(path2, ("faults", "wrap"))
        self.assertTrue(args2.json)
        self.assertEqual(args2.serial, SYNTH_SER)
        self.assertEqual(args2.wrap_cmd, ["--", "mytool", "--serial", "child-val", "--json", "--device", "child-dev"])

    def test_option_equals_value_not_mistaken_for_global_flag(self):
        args, _, path = parse_cli(self.parser, ["lock", "reconcile", "--device-key", "k", "--reason=--device", "--json"])
        self.assertEqual(path, ("lock", "reconcile"))
        self.assertIsNone(args.device)
        self.assertEqual(args.reason, "--device")
        self.assertTrue(args.json)

    def test_host_only_commands_reject_device_selector_globals(self):
        for argv in (
            ["--device", "lab-alpha", "ssim", "a.png", "b.png", "--json"],
            ["--owner", "alice", "telemetry", "stamp", "--timeline", "t.jsonl", "--frames-dir", "f", "--out", "o", "--json"],
            ["--serial", SYNTH_SER, "trace", "--json"],
        ):
            rc, out, _ = _run_main(argv)
            self.assertEqual(rc, 2)
            self.assertNotIn(SYNTH_SER, out)
            payload = json.loads(out)
            self.assertEqual(payload["reason"], "unsupported_global_flag")
            self.assertFalse(payload["retryable"])

    def test_missing_value_for_global_flag_reports_structured_error(self):
        with self.assertRaises(CliParseError) as ctx:
            parse_cli(self.parser, ["devices", "--device"])
        self.assertIsNotNone(ctx.exception.diagnostic)
        self.assertEqual(ctx.exception.diagnostic.reason, "missing_flag_value")


class StructuredDiagnosticsTests(unittest.TestCase):
    def _assert_diag(self, argv: list[str], *, reason: str, suggestion: str | None) -> dict:
        with (
            mock.patch("phonelab.__main__._handle_lock") as lock_mock,
            mock.patch("phonelab.__main__.handle_faults_cli") as faults_mock,
            mock.patch("phonelab.__main__.handle_vitals_cli") as vitals_mock,
        ):
            rc, out, _ = _run_main(argv)
            lock_mock.assert_not_called()
            faults_mock.assert_not_called()
            vitals_mock.assert_not_called()
        self.assertEqual(rc, 2, out)
        payload = json.loads(out)
        self.assertEqual(payload["schema"], RESULT_ENVELOPE_SCHEMA)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["exit_code"], 2)
        self.assertEqual(payload["reason"], reason)
        self.assertFalse(payload["retryable"])
        self.assertEqual(payload.get("suggestion"), suggestion)
        self.assertTrue(payload.get("next_action"))
        return payload

    def test_required_common_mistakes_never_silently_substitute(self):
        self._assert_diag(["lock", "list", "--json"], reason="unknown_subcommand", suggestion="lock status")
        self._assert_diag(["faults", "status", "--json"], reason="unknown_subcommand", suggestion="faults check-gpu")
        self._assert_diag(["vitals", "check-gpu", "--json"], reason="misplaced_subcommand", suggestion="faults check-gpu")

    def test_hallucinated_and_typo_commands_and_subcommands(self):
        self._assert_diag(["lock", "statu", "--json"], reason="unknown_subcommand", suggestion="lock status")
        self._assert_diag(["devics", "--json"], reason="unknown_command", suggestion="devices")
        self._assert_diag(["frobulate", "--json"], reason="unknown_command", suggestion=None)
        self._assert_diag(["devices", "list", "--json"], reason="unknown_subcommand", suggestion="devices")

    def test_bare_status_and_check_gpu_suggest_full_command(self):
        for argv in (["status"], ["status", "lab-alpha"], ["status", "--device", "lab-alpha"]):
            self._assert_diag([*argv, "--json"], reason="unknown_command", suggestion="lock status")
        for argv in (["check-gpu"], ["check-gpu", "--package", "com.example.app"]):
            self._assert_diag([*argv, "--json"], reason="unknown_command", suggestion="faults check-gpu")

    def test_misplaced_and_unknown_flags(self):
        for argv in (["--output", "snap.json"], ["--output=snap.json"]):
            self._assert_diag(["faults", "snapshot", *argv, "--json"], reason="unknown_flag", suggestion="--out")
        self._assert_diag(["lock", "status", "--ttl", "60", "--json"], reason="misplaced_flag", suggestion="lock acquire")
        self._assert_diag(["devices", "--poool", "--json"], reason="unknown_flag", suggestion="--pool")

    def test_human_readable_diagnostic_on_stderr(self):
        rc, out, err = _run_main(["lock", "list"])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("reason: unknown_subcommand (retryable=false)", err)
        self.assertIn("suggestion: lock status", err)
        self.assertIn("next:", err)


class SanitizedInvocationMetricsTests(unittest.TestCase):
    def test_disabled_by_default_under_unit_tests(self):
        env = dict(os.environ)
        env.pop("PHONELAB_METRICS_PATH", None)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(resolve_metrics_path())

    def test_metrics_jsonl_contains_only_sanitized_allowlisted_fields(self):
        rec = DeviceRecord(
            model="Synth Phone",
            kind="physical",
            transport="usb",
            codename="lab-synth",
            product="lab-synth",
            tag="synth-phone",
            hardware_id="deadbeef",
            transports=("usb",),
            serial=SYNTH_SER,
        )
        with tempfile.TemporaryDirectory() as tmp:
            metrics_file = Path(tmp) / "nested" / "invocations.jsonl"
            env = {
                "PHONELAB_METRICS_PATH": str(metrics_file),
            }
            with mock.patch("phonelab.__main__.list_devices", return_value=[rec]):
                rc_ok, _, _ = _run_main(
                    ["devices", "--serial", SYNTH_SER, "--pool-config", str(Path(tmp) / "secret.json"), "--json"],
                    env_overrides=env,
                )
            self.assertEqual(rc_ok, 0)

            rc_bad, _, _ = _run_main(
                [SYNTH_SECRET, "--serial", SYNTH_SER, "--json"],
                env_overrides=env,
            )
            self.assertEqual(rc_bad, 2)

            rc_lock_err, _, _ = _run_main(["lock", "list", "--json"], env_overrides=env)
            self.assertEqual(rc_lock_err, 2)

            raw_text = metrics_file.read_text(encoding="utf-8")
            # Must never leak serials, secrets, raw args, or local paths
            for forbidden in (SYNTH_SER, SYNTH_SECRET, "secret.json", tmp, "--pool-config", "lock list"):
                self.assertNotIn(forbidden, raw_text)

            rows = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
            self.assertEqual(len(rows), 3)
            allowed_keys = {
                "schema",
                "ts",
                "operation",
                "outcome",
                "exit_code",
                "duration_ms",
                "lease_wait_ms",
                "evidence_class",
            }
            for row in rows:
                self.assertEqual(set(row.keys()), allowed_keys)
                self.assertEqual(row["schema"], INVOCATION_SCHEMA)
                self.assertGreaterEqual(row["duration_ms"], 0)
                self.assertEqual(row["lease_wait_ms"], 0)

            self.assertEqual((rows[0]["operation"], rows[0]["outcome"], rows[0]["exit_code"], rows[0]["evidence_class"]),
                             ("devices", "ok", 0, "control"))
            self.assertEqual((rows[1]["operation"], rows[1]["outcome"], rows[1]["exit_code"], rows[1]["evidence_class"]),
                             ("unknown", "usage_error", 2, "meta"))
            self.assertEqual((rows[2]["operation"], rows[2]["outcome"], rows[2]["exit_code"], rows[2]["evidence_class"]),
                             ("unknown", "usage_error", 2, "meta"))

    def test_metrics_subprocess_explicit_disable_and_symlink_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "real.jsonl"
            link = Path(tmp) / "link.jsonl"
            target.write_text("", encoding="utf-8")
            link.symlink_to(target)
            rc, _, _ = _run_main(["--describe"], env_overrides={"PHONELAB_METRICS_PATH": str(link)})
            self.assertEqual(rc, 0)
            self.assertEqual(target.read_text(encoding="utf-8"), "")

            repo_root = Path(__file__).resolve().parent.parent
            proc = subprocess.run(
                [sys.executable, "-m", "phonelab", "--describe"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                env={**os.environ, "PHONELAB_METRICS_PATH": ""},
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["schema"], REGISTRY_SCHEMA)

    def test_help_does_not_record_invocation_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            metrics_file = Path(tmp) / "invocations.jsonl"
            with self.assertRaises(SystemExit) as ctx:
                _run_main(["--help"], env_overrides={"PHONELAB_METRICS_PATH": str(metrics_file)})
            self.assertEqual(ctx.exception.code, 0)
            self.assertFalse(metrics_file.exists())

    def test_real_lease_wait_ms_and_evidence_class_propagated(self):
        import fcntl
        import threading
        import time

        from phonelab.lock import _ensure_lock_dir, _open_nofollow_rw, _paths_for

        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            metrics_file = Path(tmp) / "invocations.jsonl"
            pool_cfg = Path(tmp) / "pool.json"
            pool_cfg.write_text(
                json.dumps(
                    {
                        "devices": [
                            {
                                "alias": "lab-wait",
                                "lock_key": "lab-wait",
                                "role": "lab",
                                "serial": SYNTH_SER,
                                "model": "Synth",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            _ensure_lock_dir(lock_dir)
            _meta, _mutex, exec_path, _q = _paths_for(lock_dir, "lab-wait")
            fd = _open_nofollow_rw(exec_path)
            fcntl.flock(fd, fcntl.LOCK_EX)

            def _release_later() -> None:
                time.sleep(0.08)
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

            releaser = threading.Thread(target=_release_later, daemon=True)
            releaser.start()
            try:
                rc, out, err = _run_main(
                    [
                        "lock",
                        "run",
                        "--device-key",
                        "lab-wait",
                        "--lock-dir",
                        str(lock_dir),
                        "--pool-config",
                        str(pool_cfg),
                        "--wait-timeout",
                        "2.0",
                        "--json",
                        "--",
                        sys.executable,
                        "-c",
                        "pass",
                    ],
                    env_overrides={"PHONELAB_METRICS_PATH": str(metrics_file)},
                )
            finally:
                releaser.join(timeout=2.0)

            self.assertEqual(rc, 0, out + err)
            rows = [json.loads(line) for line in metrics_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["operation"], "lock run")
            self.assertEqual(row["outcome"], "ok")
            self.assertEqual(row["evidence_class"], "control")
            self.assertGreaterEqual(row["lease_wait_ms"], 50)
            self.assertNotIn(SYNTH_SER, json.dumps(row))
            self.assertNotIn(str(pool_cfg), json.dumps(row))

    def test_maps_access_denied_recorded_separately_from_cli_errors(self):
        from phonelab.adb import Adb

        fake_adb = Adb(serial=SYNTH_SER, model="Synth Phone")
        fake_adb.lock_key = "synth-maps"

        with tempfile.TemporaryDirectory() as tmp:
            metrics_file = Path(tmp) / "invocations.jsonl"
            env = {"PHONELAB_METRICS_PATH": str(metrics_file)}

            with (
                mock.patch("phonelab.__main__._resolve_adb", return_value=fake_adb),
                mock.patch("phonelab.staging._resolve_pid", return_value=4242),
                mock.patch.object(fake_adb, "shell", return_value="cat: /proc/4242/maps: Permission denied"),
            ):
                # 1. Legacy strict check-maps -> MAPS_ACCESS_DENIED (exit 1, outcome=maps_denied, NOT error)
                rc_legacy, out_legacy, _ = _run_main(
                    ["check-maps", "com.example.app", "libdriver.so", "--serial", SYNTH_SER, "--json"],
                    env_overrides=env,
                )
                # 2. Evidence mode strict -> unavailable/denied (exit 1, outcome=maps_denied, NOT error)
                rc_ev_strict, _, _ = _run_main(
                    ["check-maps", "com.example.app", "libdriver.so", "--evidence", "--serial", SYNTH_SER, "--json"],
                    env_overrides=env,
                )
                # 3. Evidence mode best-effort -> unavailable/denied (exit 0, outcome=maps_denied)
                rc_ev_be, _, _ = _run_main(
                    [
                        "check-maps",
                        "com.example.app",
                        "libdriver.so",
                        "--evidence",
                        "--best-effort",
                        "--serial",
                        SYNTH_SER,
                        "--json",
                    ],
                    env_overrides=env,
                )

            # 4. Real CLI failure (invalid pid) -> outcome=error
            with (
                mock.patch("phonelab.__main__._resolve_adb", return_value=fake_adb),
                mock.patch("phonelab.staging._resolve_pid", return_value=0),
            ):
                rc_real_err, _, _ = _run_main(
                    ["check-maps", "com.example.app", "libdriver.so", "--serial", SYNTH_SER, "--json"],
                    env_overrides=env,
                )

            self.assertEqual(rc_legacy, 1)
            self.assertEqual(json.loads(out_legacy)["code"], "MAPS_ACCESS_DENIED")
            self.assertEqual(rc_ev_strict, 1)
            self.assertEqual(rc_ev_be, 0)
            self.assertEqual(rc_real_err, 1)

            raw_text = metrics_file.read_text(encoding="utf-8")
            self.assertNotIn(SYNTH_SER, raw_text)
            self.assertNotIn("com.example.app", raw_text)
            self.assertNotIn("libdriver.so", raw_text)

            rows = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
            self.assertEqual(len(rows), 4)
            outcomes = [r["outcome"] for r in rows]
            self.assertEqual(outcomes, ["maps_denied", "maps_denied", "maps_denied", "error"])
            for r in rows:
                self.assertEqual(r["evidence_class"], "verification")
            self.assertEqual(sum(1 for r in rows if r["outcome"] == "error"), 1)
            self.assertEqual(sum(1 for r in rows if r["outcome"] == "maps_denied"), 3)


if __name__ == "__main__":
    unittest.main()
