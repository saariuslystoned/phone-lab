"""Unit tests for D12 (session receipts & ABBA/BAAB evaluator) and D13 (extension boundary validators)."""
from __future__ import annotations

import hashlib
import json
import stat
import tempfile
import unittest
from pathlib import Path

from phonelab import extension_boundary
from phonelab.evidence import (
    CLAIM_LIBRARY_LOADED,
    TIER_PROCESS_MAPPING,
    VERDICT_UNAVAILABLE,
    VERDICT_VERIFIED,
    evaluate_evidence,
)
from phonelab.extension_boundary import (
    ALLOWED_LIFECYCLE_ACTIONS,
    EXTENSION_REQUEST_SCHEMA,
    EXTENSION_RESULT_SCHEMA,
    BoundaryValidationError,
    sanitize_diagnostic,
    validate_extension_request,
    validate_extension_result,
)
from phonelab.receipts import (
    BENCH_COMPARISON_SCHEMA,
    RECEIPT_SCHEMA,
    RECEIPT_SCHEMA_VERSION,
    build_abba_slot_from_artifacts,
    build_session_receipt,
    evaluate_abba_blocks,
    format_session_summary,
    hash_artifact,
    plan_abba_schedule,
    write_session_receipt,
)


def _synth_host_path(user: str = "operator", tail: str = "tmp/file.txt") -> str:
    return "/" + "Users" + "/" + user + "/" + tail


def _sample(ts: float, *, soc_c: float = 42.0, bat_c: float = 31.0, unplugged: bool = True, charge_uah: int = 3_000_000) -> dict:
    return {
        "timestamp": ts,
        "battery": {
            "status": "Discharging" if unplugged else "Charging",
            "usb_online": 0 if unplugged else 1,
            "unplugged_valid": unplugged,
            "voltage_uv": 4_000_000,
            "current_ua": -500_000,
            "charge_counter_uah": charge_uah,
            "power_mw": 2000.0,
            "temp_c": bat_c,
        },
        "thermals": {
            "max_soc_c": soc_c,
            "battery_c": bat_c,
            "skin_c": 33.0,
        },
    }


def _clean_fault_snap() -> dict:
    return {
        "logcat": {"readable": True, "counts": {}, "matches": [], "lines": []},
        "dropbox": {"readable": True, "counts": {}, "entries": []},
        "kernel": {"readable": True, "source": "dmesg", "min_ts_s": 10.0, "max_ts_s": 12.0, "events": [], "records": []},
        "pvr": {"readable": False, "present": False, "hwr_count": None, "recovery_count": None},
    }


class D12SessionReceiptTests(unittest.TestCase):
    def test_hash_build_summary_and_private_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_file = root / "logs" / "vitals.jsonl"
            raw_file.parent.mkdir(parents=True)
            content = b'{"ok":true}\n'
            raw_file.write_bytes(content)

            art = hash_artifact(raw_file, role="vitals", base_dir=root)
            self.assertEqual(art["ref"], "logs/vitals.jsonl")
            self.assertEqual(art["sha256"], hashlib.sha256(content).hexdigest())
            self.assertEqual(art["bytes"], len(content))
            self.assertEqual(art["visibility"], "private")

            link = root / "link.jsonl"
            link.symlink_to(raw_file)
            with self.assertRaises(ValueError):
                hash_artifact(link, role="vitals")

            ev = evaluate_evidence(
                package="com.example.app",
                lib_pattern=r"libvulkan_custom\.so",
                claim=CLAIM_LIBRARY_LOADED,
                pid=1234,
                source="proc_maps",
                matched_paths=["/data/data/com.example.app/files/libvulkan_custom.so"],
                observed_at_epoch=100.0,
                now_epoch=101.0,
            )
            fake_host = _synth_host_path()
            receipt = build_session_receipt(
                workload="frame-pace",
                variant="B",
                started_at_epoch=100.0,
                ended_at_epoch=112.5,
                artifacts=[art],
                capabilities={"proc_maps": "available", "kmsg": "unavailable"},
                thermals={"max_soc_c": {"min": 40.0, "max": 48.0, "avg": 44.0}},
                faults={"verdict": "clean", "clean": True},
                verification_claims=[ev],
                teardown_disposition="restored",
                teardown_details=f"restored cleanly from {fake_host} on adb -s SYNTH_TEST_SER_01",
            )
            self.assertEqual(receipt["schema"], RECEIPT_SCHEMA)
            self.assertEqual(receipt["schema_version"], RECEIPT_SCHEMA_VERSION)
            self.assertTrue(receipt["run_id"].startswith("run-"))
            self.assertEqual(receipt["timing"]["duration_s"], 12.5)
            self.assertTrue(receipt["redaction"]["raw_artifacts_private"])
            self.assertEqual(receipt["redaction"]["status"], "redacted")
            self.assertNotIn(fake_host, json.dumps(receipt))
            self.assertNotIn("SYNTH_TEST_SER_01", json.dumps(receipt))

            summary = format_session_summary(receipt)
            self.assertIn("library_loaded=verified (tier=process_mapping)", summary)
            self.assertIn("1 private", summary)
            self.assertIn("teardown: restored", summary)

            written = write_session_receipt(receipt, root / "out")
            mode_json = stat.S_IMODE(written["receipt_json"].stat().st_mode)
            mode_txt = stat.S_IMODE(written["summary_txt"].stat().st_mode)
            self.assertEqual(mode_json, 0o600)
            self.assertEqual(mode_txt, 0o600)

    def test_invalid_run_id_and_symlink_write_refused(self) -> None:
        with self.assertRaises(ValueError):
            build_session_receipt(workload="w", variant="A", run_id="../bad path")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target.json"
            target.write_text("{}", encoding="utf-8")
            (root / "receipt.json").symlink_to(target)
            rec = build_session_receipt(workload="w", variant="A")
            with self.assertRaises(ValueError):
                write_session_receipt(rec, root)


class D12AbbaBenchEvaluatorTests(unittest.TestCase):
    def test_seeded_schedule_is_deterministic_and_counterbalanced(self) -> None:
        s1 = plan_abba_schedule(block_count=4, seed=17)
        s2 = plan_abba_schedule(block_count=4, seed=17)
        self.assertEqual(s1, s2)
        for block in s1:
            self.assertIn(block["pattern"], ("ABBA", "BAAB"))
            variants = [slot["variant"] for slot in block["slots"]]
            self.assertEqual(variants.count("A"), 2)
            self.assertEqual(variants.count("B"), 2)

    def test_single_block_returns_insufficient_data_without_confidence(self) -> None:
        snap = _clean_fault_snap()
        block0 = {
            "block_index": 0,
            "pattern": "ABBA",
            "slots": [
                build_abba_slot_from_artifacts(
                    "A",
                    vitals_samples=[_sample(0.0, charge_uah=3_000_000), _sample(10.0, charge_uah=2_990_000)],
                    before_faults=snap,
                    after_faults=snap,
                ),
                build_abba_slot_from_artifacts(
                    "B",
                    vitals_samples=[_sample(20.0, charge_uah=2_990_000), _sample(28.0, charge_uah=2_982_000)],
                    before_faults=snap,
                    after_faults=snap,
                ),
                build_abba_slot_from_artifacts(
                    "B",
                    vitals_samples=[_sample(40.0, charge_uah=2_982_000), _sample(48.0, charge_uah=2_974_000)],
                    before_faults=snap,
                    after_faults=snap,
                ),
                build_abba_slot_from_artifacts(
                    "A",
                    vitals_samples=[_sample(60.0, charge_uah=2_974_000), _sample(70.0, charge_uah=2_964_000)],
                    before_faults=snap,
                    after_faults=snap,
                ),
            ],
        }
        report = evaluate_abba_blocks([block0], metric="duration_s", gate_spec={"require_unplugged": True})
        self.assertEqual(report["schema"], BENCH_COMPARISON_SCHEMA)
        self.assertEqual(report["status"], "insufficient_data")
        self.assertFalse(report["confidence_available"])
        self.assertIsNone(report["summary"])
        self.assertEqual(report["valid_block_count"], 1)
        self.assertEqual(len(report["raw_samples"]), 4)
        self.assertEqual(report["paired_block_deltas"][0]["delta_b_minus_a"], -2.0)

    def test_two_plus_blocks_paired_deltas_and_explicit_exclusions(self) -> None:
        snap = _clean_fault_snap()
        bad_snap = _clean_fault_snap()
        bad_snap["logcat"]["matches"] = [{"category": "native_signal", "line": "SIGSEGV"}]
        bad_snap["logcat"]["counts"] = {"native_signal": 1}

        def _mk_slot(variant: str, dur: float, *, soc_c: float = 42.0, unplugged: bool = True, faulted: bool = False) -> dict:
            return build_abba_slot_from_artifacts(
                variant,
                vitals_samples=[_sample(0.0, soc_c=soc_c, unplugged=unplugged), _sample(dur, soc_c=soc_c, unplugged=unplugged)],
                before_faults=snap,
                after_faults=bad_snap if faulted else snap,
            )

        blocks = [
            {
                "block_index": 0,
                "pattern": "ABBA",
                "slots": [_mk_slot("A", 10.0), _mk_slot("B", 8.0), _mk_slot("B", 8.0), _mk_slot("A", 10.0)],
            },
            {
                "block_index": 1,
                "pattern": "BAAB",
                "slots": [
                    _mk_slot("B", 9.0),
                    _mk_slot("A", 12.0),
                    _mk_slot("A", 12.0, soc_c=80.0),  # excluded by max_soc_c gate
                    _mk_slot("B", 9.0, unplugged=False),  # excluded by require_unplugged gate
                ],
            },
            {
                "block_index": 2,
                "pattern": "ABBA",
                "slots": [
                    _mk_slot("A", 11.0),
                    _mk_slot("B", 7.0, faulted=True),  # excluded by clean faults gate
                    _mk_slot("B", 7.0, faulted=True),  # incomplete pair after exclusions
                    _mk_slot("A", 11.0),
                ],
            },
        ]
        report = evaluate_abba_blocks(
            blocks,
            metric="duration_s",
            gate_spec={"require_unplugged": True, "max_soc_c": 65.0, "require_clean_faults": True},
        )
        self.assertEqual(report["status"], "ok")
        self.assertTrue(report["confidence_available"])
        self.assertEqual(report["valid_block_count"], 2)
        self.assertEqual(len(report["raw_samples"]), 12)
        self.assertEqual(report["paired_block_deltas"][0]["delta_b_minus_a"], -2.0)
        self.assertEqual(report["paired_block_deltas"][1]["delta_b_minus_a"], -3.0)
        self.assertEqual(report["summary"]["mean_delta_b_minus_a"], -2.5)
        reasons = {ex["reason"] for ex in report["exclusions"]}
        self.assertIn("gate_failed:max_soc_c>65.0", reasons)
        self.assertIn("gate_failed:require_unplugged", reasons)
        self.assertIn("gate_failed:fault_detected", reasons)
        self.assertIn("incomplete_pair", reasons)


class D13ExtensionBoundaryTests(unittest.TestCase):
    def test_no_plugin_runtime_exported(self) -> None:
        forbidden_runtime_names = ("subprocess", "importlib", "run_plugin", "load_plugin", "PluginManager")
        for name in forbidden_runtime_names:
            self.assertFalse(hasattr(extension_boundary, name), f"unexpected runtime symbol {name}")

    def test_valid_parser_request_and_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            art = root / "trace.json"
            art.write_text("{}", encoding="utf-8")

            req = validate_extension_request(
                {
                    "schema": EXTENSION_REQUEST_SCHEMA,
                    "kind": "parser",
                    "adapter_id": "vendor-neutral-parser",
                    "argv": ["ext-parser", "--input", "trace.json"],
                    "timeout_s": 10.0,
                    "max_output_bytes": 4096,
                    "artifact_refs": ["trace.json"],
                },
                allowed_artifact_roots=[root],
            )
            self.assertTrue(req["artifact_only"])

            raw_result = json.dumps(
                {
                    "schema": EXTENSION_RESULT_SCHEMA,
                    "ok": True,
                    "artifact_refs": ["trace.json"],
                    "metrics": [{"name": "frame_time_p95", "value": 16.2, "unit": "ms"}],
                    "evidence": [
                        {
                            "claim": CLAIM_LIBRARY_LOADED,
                            "verdict": VERDICT_UNAVAILABLE,
                            "evidence_tier": TIER_PROCESS_MAPPING,
                            "source": "artifact_parser",
                            "limitations": [f"read from {_synth_host_path()}"],
                        }
                    ],
                    "errors": [{"code": "WARN", "message": "adb -s SYNTH_TEST_SER_02 timeout"}],
                }
            ).encode("utf-8")
            res = validate_extension_result(raw_result, request=req, allowed_artifact_roots=[root])
            self.assertTrue(res["ok"])
            self.assertEqual(res["metrics"][0]["unit"], "ms")
            self.assertNotIn("SYNTH_TEST_SER_02", res["errors"][0]["message"])
            self.assertNotIn(_synth_host_path(), res["evidence"][0]["limitations"][0])

    def test_rejects_shell_argv_limits_traversal_pid_and_cleanup_authority(self) -> None:
        # Shell wrapper rejected
        with self.assertRaises(BoundaryValidationError) as ctx:
            validate_extension_request(
                {
                    "schema": EXTENSION_REQUEST_SCHEMA,
                    "kind": "parser",
                    "adapter_id": "bad",
                    "argv": ["sh", "-c", "echo hi"],
                    "timeout_s": 5.0,
                }
            )
        self.assertEqual(ctx.exception.code, "SHELL_EXEC_FORBIDDEN")

        # Parser with artifact_only=False rejected
        with self.assertRaises(BoundaryValidationError) as ctx:
            validate_extension_request(
                {
                    "schema": EXTENSION_REQUEST_SCHEMA,
                    "kind": "parser",
                    "adapter_id": "bad",
                    "argv": ["parser"],
                    "timeout_s": 5.0,
                    "artifact_only": False,
                }
            )
        self.assertEqual(ctx.exception.code, "PARSER_MUST_BE_ARTIFACT_ONLY")

        # Output byte limit exceeded
        with self.assertRaises(BoundaryValidationError) as ctx:
            validate_extension_result(b"{" + b" " * 1024 + b"}", max_output_bytes=128)
        self.assertEqual(ctx.exception.code, "OUTPUT_LIMIT_EXCEEDED")

        # Traversal & absolute artifact refs rejected
        for bad_ref in ("../secret.txt", "/etc/passwd", "a\\b.json", "a/*.json"):
            with self.subTest(bad_ref=bad_ref):
                with self.assertRaises(BoundaryValidationError):
                    validate_extension_result(
                        {
                            "schema": EXTENSION_RESULT_SCHEMA,
                            "ok": True,
                            "artifact_refs": [bad_ref],
                        }
                    )

        # PID / cleanup_path / serial / token authority fields rejected recursively
        for bad_key, bad_val in (
            ("pid", 1234),
            ("cleanup_path", "/data/local/tmp/foo"),
            ("delete_paths", ["/tmp/x"]),
            ("kill_pid", 99),
            ("serial", "SYNTH_TEST_SER_03"),
            ("lease_token", "tok"),
        ):
            with self.subTest(bad_key=bad_key):
                with self.assertRaises(BoundaryValidationError) as ctx:
                    validate_extension_result(
                        {
                            "schema": EXTENSION_RESULT_SCHEMA,
                            "ok": True,
                            "proposed_actions": [{"action": "verify_state", bad_key: bad_val}],
                        }
                    )
                self.assertEqual(ctx.exception.code, "AUTHORITY_FIELD_REJECTED")

        # Metric missing unit rejected
        with self.assertRaises(BoundaryValidationError) as ctx:
            validate_extension_result(
                {
                    "schema": EXTENSION_RESULT_SCHEMA,
                    "ok": True,
                    "metrics": [{"name": "fps", "value": 60}],
                }
            )
        self.assertEqual(ctx.exception.code, "METRIC_UNIT_REQUIRED")

        # Parser forbidden from proposing actions
        with self.assertRaises(BoundaryValidationError) as ctx:
            validate_extension_result(
                {
                    "schema": EXTENSION_RESULT_SCHEMA,
                    "ok": True,
                    "proposed_actions": [{"action": "verify_state"}],
                },
                request={"kind": "parser", "max_output_bytes": 4096},
            )
        self.assertEqual(ctx.exception.code, "PARSER_ACTION_FORBIDDEN")

    def test_lifecycle_adapter_allowlist_and_role_lease_policy(self) -> None:
        self.assertIn("verify_state", ALLOWED_LIFECYCLE_ACTIONS)
        # Non-allowlisted action rejected
        with self.assertRaises(BoundaryValidationError) as ctx:
            validate_extension_result(
                {
                    "schema": EXTENSION_RESULT_SCHEMA,
                    "ok": True,
                    "proposed_actions": [{"action": "rm_rf_device"}],
                },
                request={"kind": "lifecycle_adapter", "max_output_bytes": 4096},
                role="lab",
                lease_active=True,
            )
        self.assertEqual(ctx.exception.code, "ACTION_NOT_ALLOWLISTED")

        # Without lease -> requires_lease
        no_lease = validate_extension_result(
            {
                "schema": EXTENSION_RESULT_SCHEMA,
                "ok": True,
                "proposed_actions": [{"action": "request_restore", "reason": "done"}],
            },
            request={"kind": "lifecycle_adapter", "max_output_bytes": 4096},
            role="lab",
            lease_active=False,
        )
        self.assertEqual(no_lease["proposed_actions"][0]["core_decision"], "requires_lease")

        # Personal role blocks lab-only actions
        personal = validate_extension_result(
            {
                "schema": EXTENSION_RESULT_SCHEMA,
                "ok": True,
                "proposed_actions": [
                    {"action": "request_restore"},
                    {"action": "verify_state"},
                ],
            },
            request={"kind": "lifecycle_adapter", "max_output_bytes": 4096},
            role="personal",
            lease_active=True,
        )
        self.assertEqual(personal["proposed_actions"][0]["core_decision"], "blocked_role_personal")
        self.assertEqual(personal["proposed_actions"][1]["core_decision"], "approved_for_core_validation")

    def test_sanitize_diagnostic_scrubs_sensitive_tokens(self) -> None:
        raw = f"err\x00 on {_synth_host_path('alice', 'secret')} adb -s SYNTH_TEST_SER_09"
        clean = sanitize_diagnostic(raw)
        self.assertNotIn("\x00", clean)
        self.assertNotIn("alice", clean)
        self.assertNotIn("SYNTH_TEST_SER_09", clean)
        self.assertIn("<host-path>", clean)


if __name__ == "__main__":
    unittest.main()
