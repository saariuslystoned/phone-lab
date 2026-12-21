"""D11 unit tests and D16 evidence fixture matrix tests.

Asserts zero false `verified` verdicts across denial-only, staged-but-unused,
alternative-renderer (`fallback`), stale, unrelated-process, contradictory,
generic graphics counter, visual similarity, and isolated loader error cases.
"""
from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from phonelab.__main__ import main
from phonelab.adb import AdbError
from phonelab.evidence import (
    CLAIM_ACTIVE_RENDERER,
    CLAIM_LIBRARY_LOADED,
    EVIDENCE_SCHEMA,
    TIER_CORROBORATED,
    TIER_NONE,
    TIER_PROCESS_MAPPING,
    VERDICT_FALLBACK,
    VERDICT_UNAVAILABLE,
    VERDICT_VERIFIED,
    evaluate_evidence,
)
from phonelab.staging import StagingError, check_maps


class NonRootFakeAdb:
    def __init__(self) -> None:
        self.serial = "SYNTH_EVIDENCE_SERIAL"
        self.tag = "test-device"
        self.calls: list[tuple[str, ...]] = []
        self.pidof_map: dict[str, str] = {"com.example.app": "2468"}
        self.maps_by_method: dict[str, str] = {}

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>")

    def shell(self, *args: str, timeout: float = 15.0) -> str:
        self.calls.append(tuple(args))
        if args[0] == "pidof":
            return self.pidof_map.get(args[1], "")
        if args[0] == "ps":
            return ""
        if args[0] == "run-as":
            val = self.maps_by_method.get("run-as", "ERR:run-as: package not debuggable")
            if val.startswith("ERR:"):
                raise AdbError(val[4:])
            return val
        if args[0] == "cat" and args[1].startswith("/proc/"):
            val = self.maps_by_method.get("shell", "ERR:Permission denied")
            if val.startswith("ERR:"):
                raise AdbError(val[4:])
            return val
        if args[0] == "su":
            val = self.maps_by_method.get("su", "ERR:Permission denied")
            if val.startswith("ERR:"):
                raise AdbError(val[4:])
            return val
        return ""


class D16EvidenceFixtureMatrixTests(unittest.TestCase):
    """Matrix verifying zero false `verified` verdicts across deceptive/weak fixtures."""

    def test_matrix_zero_false_verified_verdicts(self) -> None:
        now = 1_700_000_100.0
        pkg = "com.example.app"
        pat = r"libvulkan_custom\.so"
        pid = 2468
        launch_id = "launch-001"

        # Fixture matrix: (name, kwargs, expected_verdict)
        fixtures: list[tuple[str, dict, str]] = [
            (
                "denial_only_library_loaded",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_LIBRARY_LOADED,
                    pid=pid,
                    denied=True,
                    denial_reason="run-as denied; shell denied",
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "denial_only_active_renderer",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_ACTIVE_RENDERER,
                    pid=pid,
                    observations=[
                        {"source": "denied", "denied": True, "reason": "EACCES", "observed_at_epoch": now}
                    ],
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "staged_but_unused",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_LIBRARY_LOADED,
                    pid=pid,
                    expected_launch_id=launch_id,
                    observations=[
                        {
                            "source": "staged_file",
                            "package": pkg,
                            "pid": pid,
                            "launch_id": launch_id,
                            "paths": ["/data/data/com.example.app/files/libvulkan_custom.so"],
                            "observed_at_epoch": now,
                        }
                    ],
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "alternative_renderer_authoritative_fallback",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_ACTIVE_RENDERER,
                    pid=pid,
                    expected_pid=pid,
                    launch_id=launch_id,
                    expected_launch_id=launch_id,
                    observations=[
                        {
                            "source": "authoritative_renderer_trace",
                            "package": pkg,
                            "pid": pid,
                            "launch_id": launch_id,
                            "active_renderer": "/data/local/tmp/libvulkan_swiftshader.so",
                            "observed_at_epoch": now - 1.0,
                        }
                    ],
                    now_epoch=now,
                ),
                VERDICT_FALLBACK,
            ),
            (
                "alternative_renderer_proc_maps_fallback",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_LIBRARY_LOADED,
                    pid=pid,
                    expected_pid=pid,
                    source="proc_maps",
                    matched_paths=[],
                    fallback_libraries=["/vendor/lib64/hw/vulkan.adreno.so"],
                    observed_at_epoch=now - 1.0,
                    now_epoch=now,
                ),
                VERDICT_FALLBACK,
            ),
            (
                "stale_proc_maps",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_LIBRARY_LOADED,
                    pid=pid,
                    source="proc_maps",
                    matched_paths=["/data/data/com.example.app/files/libvulkan_custom.so"],
                    observed_at_epoch=now - 120.0,
                    now_epoch=now,
                    max_age_s=30.0,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "stale_active_renderer",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_ACTIVE_RENDERER,
                    pid=pid,
                    expected_pid=pid,
                    launch_id=launch_id,
                    expected_launch_id=launch_id,
                    observations=[
                        {
                            "source": "authoritative_renderer_trace",
                            "package": pkg,
                            "pid": pid,
                            "launch_id": launch_id,
                            "active_renderer": "libvulkan_custom.so",
                            "observed_at_epoch": now - 90.0,
                        },
                        {
                            "source": "proc_maps",
                            "package": pkg,
                            "pid": pid,
                            "launch_id": launch_id,
                            "mapped_paths": ["/data/data/com.example.app/files/libvulkan_custom.so"],
                            "observed_at_epoch": now - 90.0,
                        },
                    ],
                    now_epoch=now,
                    max_age_s=30.0,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "unrelated_process_pid_mismatch",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_LIBRARY_LOADED,
                    pid=9999,
                    expected_pid=pid,
                    source="proc_maps",
                    matched_paths=["/data/data/com.example.app/files/libvulkan_custom.so"],
                    observed_at_epoch=now - 1.0,
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "unrelated_process_package_mismatch",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_LIBRARY_LOADED,
                    pid=pid,
                    observations=[
                        {
                            "source": "proc_maps",
                            "package": "com.example.other",
                            "pid": pid,
                            "mapped_paths": ["/data/data/com.example.other/files/libvulkan_custom.so"],
                            "observed_at_epoch": now - 1.0,
                        }
                    ],
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "unrelated_launch_id_mismatch",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_ACTIVE_RENDERER,
                    pid=pid,
                    expected_pid=pid,
                    expected_launch_id="launch-current",
                    observations=[
                        {
                            "source": "authoritative_renderer_trace",
                            "package": pkg,
                            "pid": pid,
                            "launch_id": "launch-previous",
                            "active_renderer": "libvulkan_custom.so",
                            "observed_at_epoch": now - 1.0,
                        },
                        {
                            "source": "proc_maps",
                            "package": pkg,
                            "pid": pid,
                            "launch_id": "launch-previous",
                            "mapped_paths": ["/data/data/com.example.app/files/libvulkan_custom.so"],
                            "observed_at_epoch": now - 1.0,
                        },
                    ],
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "contradictory_proc_maps_both_expected_and_fallback",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_LIBRARY_LOADED,
                    pid=pid,
                    source="proc_maps",
                    matched_paths=["/data/data/com.example.app/files/libvulkan_custom.so"],
                    fallback_libraries=["/vendor/lib64/hw/vulkan.adreno.so"],
                    observed_at_epoch=now - 1.0,
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "contradictory_authoritative_vs_proc_maps",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_ACTIVE_RENDERER,
                    pid=pid,
                    expected_pid=pid,
                    launch_id=launch_id,
                    expected_launch_id=launch_id,
                    observations=[
                        {
                            "source": "proc_maps",
                            "package": pkg,
                            "pid": pid,
                            "launch_id": launch_id,
                            "mapped_paths": ["/data/data/com.example.app/files/libvulkan_custom.so"],
                            "observed_at_epoch": now - 1.0,
                        },
                        {
                            "source": "authoritative_renderer_trace",
                            "package": pkg,
                            "pid": pid,
                            "launch_id": launch_id,
                            "active_renderer": "/data/local/tmp/libvulkan_swiftshader.so",
                            "observed_at_epoch": now - 1.0,
                        },
                    ],
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "contradictory_loader_error_with_maps_match",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_LIBRARY_LOADED,
                    pid=pid,
                    observations=[
                        {
                            "source": "proc_maps",
                            "package": pkg,
                            "pid": pid,
                            "mapped_paths": ["/data/data/com.example.app/files/libvulkan_custom.so"],
                            "observed_at_epoch": now - 1.0,
                        },
                        {
                            "source": "loader_error",
                            "package": pkg,
                            "pid": pid,
                            "observed_at_epoch": now - 1.0,
                        },
                    ],
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "generic_graphics_counter_only",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_ACTIVE_RENDERER,
                    pid=pid,
                    observations=[
                        {"source": "gfx_counter", "package": pkg, "pid": pid, "observed_at_epoch": now}
                    ],
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "visual_similarity_only",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_ACTIVE_RENDERER,
                    pid=pid,
                    observations=[
                        {"source": "visual_similarity", "package": pkg, "pid": pid, "observed_at_epoch": now}
                    ],
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "isolated_loader_error_only",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_LIBRARY_LOADED,
                    pid=pid,
                    observations=[
                        {"source": "loader_error", "package": pkg, "pid": pid, "observed_at_epoch": now}
                    ],
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "proc_maps_cannot_verify_active_renderer",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_ACTIVE_RENDERER,
                    pid=pid,
                    source="proc_maps",
                    matched_paths=["/data/data/com.example.app/files/libvulkan_custom.so"],
                    observed_at_epoch=now - 1.0,
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "authoritative_without_corroboration",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_ACTIVE_RENDERER,
                    pid=pid,
                    expected_pid=pid,
                    launch_id=launch_id,
                    expected_launch_id=launch_id,
                    observations=[
                        {
                            "source": "authoritative_renderer_trace",
                            "package": pkg,
                            "pid": pid,
                            "launch_id": launch_id,
                            "active_renderer": "libvulkan_custom.so",
                            "observed_at_epoch": now - 1.0,
                        }
                    ],
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
            (
                "authoritative_without_launch_id",
                dict(
                    package=pkg,
                    lib_pattern=pat,
                    claim=CLAIM_ACTIVE_RENDERER,
                    pid=pid,
                    expected_pid=pid,
                    observations=[
                        {
                            "source": "authoritative_renderer_trace",
                            "package": pkg,
                            "pid": pid,
                            "active_renderer": "libvulkan_custom.so",
                            "observed_at_epoch": now - 1.0,
                        },
                        {
                            "source": "proc_maps",
                            "package": pkg,
                            "pid": pid,
                            "mapped_paths": ["/data/data/com.example.app/files/libvulkan_custom.so"],
                            "observed_at_epoch": now - 1.0,
                        },
                    ],
                    now_epoch=now,
                ),
                VERDICT_UNAVAILABLE,
            ),
        ]

        for name, kwargs, expected_verdict in fixtures:
            with self.subTest(fixture=name):
                res = evaluate_evidence(**kwargs)
                self.assertEqual(res["schema"], EVIDENCE_SCHEMA)
                self.assertNotEqual(res["verdict"], VERDICT_VERIFIED, f"false verified on {name}")
                self.assertFalse(res["verified"], f"verified flag true on {name}")
                self.assertEqual(res["verdict"], expected_verdict)
                self.assertIn("claim", res)
                self.assertIn("verdict", res)
                self.assertIn("evidence_tier", res)
                self.assertIn("source", res)
                self.assertIn("freshness", res)
                self.assertIn("process_binding", res)
                self.assertIn("limitations", res)
                self.assertTrue(len(res["limitations"]) >= 1)


class D11CheckMapsEvidenceModeTests(unittest.TestCase):
    def test_authoritative_corroborated_active_renderer_verifies(self) -> None:
        now = 1_700_000_200.0
        res = evaluate_evidence(
            package="com.example.app",
            lib_pattern=r"libvulkan_custom\.so",
            claim=CLAIM_ACTIVE_RENDERER,
            pid=2468,
            expected_pid=2468,
            launch_id="launch-abc",
            expected_launch_id="launch-abc",
            observations=[
                {
                    "source": "authoritative_renderer_trace",
                    "package": "com.example.app",
                    "pid": 2468,
                    "launch_id": "launch-abc",
                    "active_renderer": "libvulkan_custom.so",
                    "observed_at_epoch": now - 2.0,
                },
                {
                    "source": "proc_maps",
                    "package": "com.example.app",
                    "pid": 2468,
                    "launch_id": "launch-abc",
                    "mapped_paths": ["/data/data/com.example.app/files/libvulkan_custom.so"],
                    "observed_at_epoch": now - 1.0,
                },
            ],
            now_epoch=now,
        )
        self.assertEqual(res["claim"], CLAIM_ACTIVE_RENDERER)
        self.assertEqual(res["verdict"], VERDICT_VERIFIED)
        self.assertEqual(res["evidence_tier"], TIER_CORROBORATED)
        self.assertTrue(res["verified"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["exit_code"], 0)

    def test_non_root_evidence_mode_never_calls_su_and_strict_vs_best_effort(self) -> None:
        adb = NonRootFakeAdb()
        adb.maps_by_method["run-as"] = "ERR:run-as: package not debuggable"
        adb.maps_by_method["shell"] = "ERR:Permission denied"
        adb.maps_by_method["su"] = "7f00000000-7f00010000 r-xp 0 0 1 /data/data/com.example.app/files/libvulkan_custom.so\n"

        # Strict mode: returns unavailable, never escalates to su, exit_code=1
        strict_res = check_maps(adb, "com.example.app", r"libvulkan_custom\.so", evidence_mode=True)
        self.assertEqual(strict_res["verdict"], VERDICT_UNAVAILABLE)
        self.assertEqual(strict_res["evidence_tier"], TIER_NONE)
        self.assertFalse(strict_res["verified"])
        self.assertFalse(strict_res["ok"])
        self.assertEqual(strict_res["exit_code"], 1)
        self.assertFalse(any(call[0] == "su" for call in adb.calls))

        # Best-effort mode: continues with exit_code=0 while NEVER reporting verified
        be_res = check_maps(
            adb, "com.example.app", r"libvulkan_custom\.so", evidence_mode=True, best_effort=True
        )
        self.assertEqual(be_res["verdict"], VERDICT_UNAVAILABLE)
        self.assertFalse(be_res["verified"])
        self.assertTrue(be_res["best_effort"])
        self.assertTrue(be_res["ok"])
        self.assertEqual(be_res["exit_code"], 0)
        self.assertFalse(any(call[0] == "su" for call in adb.calls))

        # Legacy mode still preserves historical behavior (uses su when run-as/shell fail)
        legacy_res = check_maps(adb, "com.example.app", r"libvulkan_custom\.so")
        self.assertTrue(legacy_res["ok"])
        self.assertTrue(legacy_res["loaded"])
        self.assertEqual(legacy_res["access_method"], "su")
        self.assertNotIn("evidence_tier", legacy_res)

    def test_proc_maps_verifies_library_loaded_only_via_cli(self) -> None:
        adb = NonRootFakeAdb()
        adb.maps_by_method["run-as"] = (
            "7f00000000-7f00010000 r-xp 00000000 fd:00 1 /data/data/com.example.app/files/libvulkan_custom.so\n"
            "7f00020000-7f00030000 r-xp 00000000 fd:00 2 /system/lib64/libc.so\n"
        )
        with patch("phonelab.__main__._resolve_adb", return_value=adb):
            buf_ok = io.StringIO()
            with redirect_stdout(buf_ok):
                rc_ok = main(["check-maps", "com.example.app", r"libvulkan_custom\.so", "--evidence", "--json"])
            self.assertEqual(rc_ok, 0)
            p_ok = json.loads(buf_ok.getvalue())
            self.assertEqual(p_ok["claim"], CLAIM_LIBRARY_LOADED)
            self.assertEqual(p_ok["verdict"], VERDICT_VERIFIED)
            self.assertEqual(p_ok["evidence_tier"], TIER_PROCESS_MAPPING)
            self.assertTrue(p_ok["verified"])

            buf_ar = io.StringIO()
            with redirect_stdout(buf_ar):
                rc_ar = main([
                    "check-maps", "com.example.app", r"libvulkan_custom\.so",
                    "--evidence", "--claim", "active_renderer", "--json",
                ])
            self.assertEqual(rc_ar, 1)
            p_ar = json.loads(buf_ar.getvalue())
            self.assertEqual(p_ar["claim"], CLAIM_ACTIVE_RENDERER)
            self.assertEqual(p_ar["verdict"], VERDICT_UNAVAILABLE)
            self.assertEqual(p_ar["evidence_tier"], TIER_PROCESS_MAPPING)
            self.assertFalse(p_ar["verified"])

            # Best-effort on active_renderer returns 0 with unavailable clearly recorded
            buf_be = io.StringIO()
            with redirect_stdout(buf_be):
                rc_be = main([
                    "check-maps", "com.example.app", r"libvulkan_custom\.so",
                    "--evidence", "--claim", "active_renderer", "--best-effort", "--json",
                ])
            self.assertEqual(rc_be, 0)
            p_be = json.loads(buf_be.getvalue())
            self.assertEqual(p_be["verdict"], VERDICT_UNAVAILABLE)
            self.assertFalse(p_be["verified"])

    def test_best_effort_still_fails_on_fallback_and_legacy_denial_raises(self) -> None:
        adb = NonRootFakeAdb()
        adb.maps_by_method["run-as"] = (
            "7f00000000-7f00010000 r-xp 00000000 fd:00 3 /vendor/lib64/hw/vulkan.adreno.so\n"
        )
        fb = check_maps(
            adb, "com.example.app", r"libvulkan_custom\.so", evidence_mode=True, best_effort=True
        )
        self.assertEqual(fb["verdict"], VERDICT_FALLBACK)
        self.assertFalse(fb["verified"])
        self.assertFalse(fb["ok"])
        self.assertEqual(fb["exit_code"], 3)

        adb.maps_by_method["run-as"] = "ERR:Permission denied"
        with self.assertRaises(StagingError) as ctx:
            check_maps(adb, "com.example.app", "libvulkan")
        self.assertEqual(ctx.exception.code, "MAPS_ACCESS_DENIED")


if __name__ == "__main__":
    unittest.main()
