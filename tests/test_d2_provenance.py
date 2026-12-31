"""Unit tests for D2 runtime provenance collection, verification, and receipt integration."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from phonelab.faults import diff_fault_snapshots
from phonelab.provenance import (
    RUNTIME_PROVENANCE_SCHEMA,
    ProvenanceError,
    collect_runtime_provenance,
    validate_runtime_provenance,
    verify_runtime_provenance,
)
from phonelab.receipts import (
    RECEIPT_SCHEMA,
    _check_slot_gates,
    build_abba_slot_from_artifacts,
    build_session_receipt,
    evaluate_abba_blocks,
    format_session_summary,
    validate_session_receipt,
)


def _synth_users_path(user: str = "operator", tail: str = "work/phone-lab") -> str:
    return "/" + "Users" + "/" + user + "/" + tail


def _synth_home_path(user: str = "operator", tail: str = "venv/bin/python3") -> str:
    return "/" + "home" + "/" + user + "/" + tail


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Operator",
        "GIT_AUTHOR_EMAIL": "operator@example.com",
        "GIT_COMMITTER_NAME": "Test Operator",
        "GIT_COMMITTER_EMAIL": "operator@example.com",
    }
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path, *, content: str = "hello\n", msg: str = "initial commit") -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo)], capture_output=True, text=True, check=True)
    (repo / "README.md").write_text(content, encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _sample(ts: float, *, soc_c: float = 42.0, unplugged: bool = True) -> dict:
    return {
        "timestamp": ts,
        "battery": {
            "status": "Discharging" if unplugged else "Charging",
            "usb_online": 0 if unplugged else 1,
            "unplugged_valid": unplugged,
            "voltage_uv": 4_000_000,
            "current_ua": -500_000,
            "charge_counter_uah": 3_000_000,
            "power_mw": 2000.0,
            "temp_c": 31.0,
        },
        "thermals": {
            "max_soc_c": soc_c,
            "battery_c": 31.0,
            "skin_c": 33.0,
        },
    }


def _clean_fault_snap(*, tail_start_s: float = 10.0, tail_end_s: float = 12.0) -> dict:
    return {
        "logcat": {
            "readable": True,
            "counts": {},
            "matches": [],
            "lines": [],
            "window_start_s": tail_start_s,
            "window_end_s": tail_end_s,
        },
        "dropbox": {"readable": True, "counts": {}, "entries": []},
        "kernel": {
            "readable": True,
            "source": "dmesg",
            "min_ts_s": tail_start_s,
            "max_ts_s": tail_end_s,
            "events": [],
            "records": [],
        },
        "pvr": {"readable": False, "present": False, "hwr_count": None, "recovery_count": None},
    }


class D2RuntimeProvenanceCollectionTests(unittest.TestCase):
    def test_clean_dirty_untracked_non_git_nested_and_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            sha1 = _init_repo(repo)
            self.assertEqual(len(sha1), 40)

            # 1. Clean checkout
            clean_prov = collect_runtime_provenance(package_root=repo)
            self.assertEqual(clean_prov["schema"], RUNTIME_PROVENANCE_SCHEMA)
            self.assertEqual(clean_prov["checkout_status"], "clean")
            self.assertEqual(clean_prov["git_sha"], sha1)
            self.assertIs(clean_prov["git_dirty"], False)
            self.assertEqual(clean_prov["package_root"], os.path.realpath(repo))
            self.assertEqual(
                clean_prov["package_root_sha256"],
                hashlib.sha256(os.path.realpath(repo).encode("utf-8")).hexdigest(),
            )
            self.assertIsInstance(clean_prov["safe_path_isolated"], bool)
            self.assertIsInstance(clean_prov["python_version"], str)
            self.assertTrue(clean_prov["python_version"])

            # 2. Nested subdirectory inside parent repo must NOT leak parent SHA
            nested = repo / "nested" / "pkg"
            nested.mkdir(parents=True)
            nested_prov = collect_runtime_provenance(package_root=nested)
            self.assertEqual(nested_prov["checkout_status"], "unverifiable")
            self.assertIsNone(nested_prov["git_sha"])
            self.assertIsNone(nested_prov["git_dirty"])

            # 3. Untracked file inside repo -> dirty
            untracked = repo / "scratch.txt"
            untracked.write_text("temp\n", encoding="utf-8")
            untracked_prov = collect_runtime_provenance(package_root=repo)
            self.assertEqual(untracked_prov["checkout_status"], "dirty")
            self.assertIs(untracked_prov["git_dirty"], True)
            self.assertEqual(untracked_prov["git_sha"], sha1)
            untracked.unlink()

            # 4. Modified tracked file -> dirty
            (repo / "README.md").write_text("modified\n", encoding="utf-8")
            dirty_prov = collect_runtime_provenance(package_root=repo)
            self.assertEqual(dirty_prov["checkout_status"], "dirty")
            self.assertIs(dirty_prov["git_dirty"], True)
            self.assertEqual(dirty_prov["git_sha"], sha1)
            (repo / "README.md").write_text("hello\n", encoding="utf-8")

            # 5. Non-git directory -> unverifiable
            non_git = base / "plain_dir"
            non_git.mkdir()
            non_git_prov = collect_runtime_provenance(package_root=non_git)
            self.assertEqual(non_git_prov["checkout_status"], "unverifiable")
            self.assertIsNone(non_git_prov["git_sha"])
            self.assertIsNone(non_git_prov["git_dirty"])

            # 6. Real git worktree -> clean and exact SHA
            wt = base / "repo-wt"
            _git(repo, "worktree", "add", "-b", "wt-branch", str(wt))
            wt_prov = collect_runtime_provenance(package_root=wt)
            self.assertEqual(wt_prov["checkout_status"], "clean")
            self.assertIs(wt_prov["git_dirty"], False)
            self.assertEqual(wt_prov["git_sha"], sha1)
            self.assertEqual(wt_prov["package_root"], os.path.realpath(wt))

    def test_git_timeout_or_missing_binary_is_unverifiable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo)
            with mock.patch(
                "phonelab.provenance.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["git"], timeout=0.01),
            ):
                prov = collect_runtime_provenance(package_root=repo, git_timeout_s=0.01)
            self.assertEqual(prov["checkout_status"], "unverifiable")
            self.assertIsNone(prov["git_sha"])
            self.assertIsNone(prov["git_dirty"])

            with mock.patch(
                "phonelab.provenance.subprocess.run",
                side_effect=FileNotFoundError("git not found"),
            ):
                prov_missing = collect_runtime_provenance(package_root=repo)
            self.assertEqual(prov_missing["checkout_status"], "unverifiable")
            self.assertIsNone(prov_missing["git_sha"])
            self.assertIsNone(prov_missing["git_dirty"])

    def test_redact_paths_scrubs_home_paths_preserving_digests_and_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            sha1 = _init_repo(repo)
            fake_exec = _synth_home_path("operator", "venv/bin/python3")
            fake_root_str = _synth_users_path("operator", "src/phone-lab")

            # Use a mocked realpath so synthetic home paths need not exist on disk.
            real_realpath = os.path.realpath

            def _fake_realpath(p: str | os.PathLike[str]) -> str:
                s = os.fspath(p)
                if s == fake_exec or s == fake_root_str:
                    return s
                return real_realpath(s)

            with (
                mock.patch("phonelab.provenance.os.path.realpath", side_effect=_fake_realpath),
                mock.patch(
                    "phonelab.provenance._run_git_readonly",
                    side_effect=[
                        subprocess.CompletedProcess(["git"], 0, stdout=fake_root_str + "\n", stderr=""),
                        subprocess.CompletedProcess(["git"], 0, stdout=sha1 + "\n", stderr=""),
                        subprocess.CompletedProcess(["git"], 0, stdout="", stderr=""),
                    ],
                ),
            ):
                prov = collect_runtime_provenance(
                    package_root=fake_root_str,
                    executable=fake_exec,
                    redact_paths=True,
                )

            self.assertEqual(prov["executable_path"], "<host-path>")
            self.assertEqual(prov["package_root"], "<host-path>")
            self.assertEqual(prov["executable_name"], "python3")
            self.assertEqual(
                prov["executable_path_sha256"],
                hashlib.sha256(fake_exec.encode("utf-8")).hexdigest(),
            )
            self.assertEqual(
                prov["package_root_sha256"],
                hashlib.sha256(fake_root_str.encode("utf-8")).hexdigest(),
            )
            self.assertEqual(prov["git_sha"], sha1)
            self.assertIs(prov["git_dirty"], False)
            self.assertEqual(prov["checkout_status"], "clean")
            self.assertNotIn("operator", json.dumps(prov))


class D2RuntimeProvenanceVerifyTests(unittest.TestCase):
    def test_verify_ancestor_stale_dirty_unverifiable_and_root_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            sha1 = _init_repo(repo)

            (repo / "module.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", "module.py")
            _git(repo, "commit", "-m", "second commit")
            sha2 = _git(repo, "rev-parse", "HEAD")

            # Unrelated repo with a different commit
            other_repo = base / "other"
            other_sha = _init_repo(other_repo, content="other repo\n", msg="other initial")

            # 1. Passes on ancestor commit & exact root
            res = verify_runtime_provenance(
                min_git_sha=sha1,
                require_clean=True,
                expected_package_root=repo,
                package_root=repo,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["provenance"]["git_sha"], sha2)
            self.assertEqual(res["provenance"]["checkout_status"], "clean")

            # Verify read-only: HEAD and status unchanged
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), sha2)
            self.assertEqual(_git(repo, "status", "--porcelain"), "")

            # 2. Fails closed (stale_checkout) on unrelated/newer commit or invalid hex
            for bad_min in (other_sha, "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef", "not-a-sha"):
                with self.subTest(bad_min=bad_min):
                    with self.assertRaises(ProvenanceError) as ctx:
                        verify_runtime_provenance(min_git_sha=bad_min, package_root=repo)
                    self.assertEqual(ctx.exception.reason, "stale_checkout")

            # 3. Fails closed (package_root_mismatch) on wrong expected root
            with self.assertRaises(ProvenanceError) as ctx:
                verify_runtime_provenance(expected_package_root=other_repo, package_root=repo)
            self.assertEqual(ctx.exception.reason, "package_root_mismatch")

            # 4. Fails closed (dirty_checkout) when repo has uncommitted changes
            (repo / "module.py").write_text("x = 2\n", encoding="utf-8")
            with self.assertRaises(ProvenanceError) as ctx:
                verify_runtime_provenance(require_clean=True, package_root=repo)
            self.assertEqual(ctx.exception.reason, "dirty_checkout")

            # 5. Fails closed (unverifiable_checkout) on non-git dir
            non_git = base / "non_git"
            non_git.mkdir()
            with self.assertRaises(ProvenanceError) as ctx:
                verify_runtime_provenance(require_clean=True, package_root=non_git)
            self.assertEqual(ctx.exception.reason, "unverifiable_checkout")

            with self.assertRaises(ProvenanceError) as ctx:
                verify_runtime_provenance(min_git_sha=sha1, package_root=non_git)
            self.assertEqual(ctx.exception.reason, "unverifiable_checkout")


class D2ReceiptAndGateIntegrationTests(unittest.TestCase):
    def test_receipt_auto_records_and_validates_provenance_and_legacy_compat(self) -> None:
        fake_exec = _synth_users_path("operator", "venv/bin/python3")
        fake_root = _synth_home_path("operator", "checkout/phone-lab")
        prov_in = {
            "schema": RUNTIME_PROVENANCE_SCHEMA,
            "executable_path": f"{fake_exec} adb -s SYNTH_TEST_PROV_01",
            "executable_name": "python3",
            "executable_path_sha256": "a" * 64,
            "package_root": fake_root,
            "package_root_sha256": "b" * 64,
            "git_sha": "c" * 40,
            "git_dirty": False,
            "checkout_status": "clean",
            "safe_path_isolated": True,
            "python_version": "3.12.0",
        }

        # Auto-populated receipt
        auto_rec = build_session_receipt(workload="frame-pace", variant="A")
        self.assertEqual(auto_rec["schema"], RECEIPT_SCHEMA)
        self.assertIn("runtime_provenance", auto_rec)
        rp_auto = auto_rec["runtime_provenance"]
        self.assertEqual(rp_auto["schema"], RUNTIME_PROVENANCE_SCHEMA)
        self.assertRegex(rp_auto["executable_path_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(rp_auto["package_root_sha256"], r"^[0-9a-f]{64}$")
        users_prefix = "/" + "Users" + "/"
        home_prefix = "/" + "home" + "/"
        self.assertNotIn(users_prefix, rp_auto["executable_path"])
        self.assertNotIn(home_prefix, rp_auto["executable_path"])
        self.assertNotIn(users_prefix, rp_auto["package_root"])
        self.assertNotIn(home_prefix, rp_auto["package_root"])

        summary_auto = format_session_summary(auto_rec)
        self.assertIn("provenance: sha=", summary_auto)
        self.assertIn("exec_sha=", summary_auto)

        # Explicit provenance gets validated and scrubbed
        rec = build_session_receipt(
            workload="frame-pace",
            variant="B",
            runtime_provenance=prov_in,
        )
        rp = rec["runtime_provenance"]
        self.assertNotIn("operator", json.dumps(rp))
        self.assertNotIn("SYNTH_TEST_PROV_01", json.dumps(rp))
        self.assertEqual(rp["executable_path_sha256"], "a" * 64)
        self.assertEqual(rp["package_root_sha256"], "b" * 64)
        self.assertEqual(rp["git_sha"], "c" * 40)

        summary = format_session_summary(rec)
        self.assertIn(f"provenance: sha={'c' * 12} (clean) exec_sha={'a' * 12}", summary)

        validated = validate_session_receipt(rec)
        self.assertEqual(validated["runtime_provenance"]["git_sha"], "c" * 40)

        # Legacy receipt without runtime_provenance remains valid
        legacy = dict(auto_rec)
        legacy.pop("runtime_provenance", None)
        validated_legacy = validate_session_receipt(legacy)
        self.assertNotIn("runtime_provenance", validated_legacy)
        self.assertNotIn("provenance:", format_session_summary(validated_legacy))

    def test_validate_runtime_provenance_rejects_contradictions_and_bad_fields(self) -> None:
        base_valid = {
            "schema": RUNTIME_PROVENANCE_SCHEMA,
            "executable_path": "<host-path>",
            "executable_name": "python3",
            "executable_path_sha256": "a" * 64,
            "package_root": "<host-path>",
            "package_root_sha256": "b" * 64,
            "git_sha": "d" * 40,
            "git_dirty": False,
            "checkout_status": "clean",
            "safe_path_isolated": True,
            "python_version": "3.12.0",
        }
        self.assertEqual(validate_runtime_provenance(base_valid)["checkout_status"], "clean")

        bad_cases: list[dict] = [
            {**base_valid, "checkout_status": "clean", "git_dirty": True},
            {**base_valid, "checkout_status": "clean", "git_dirty": None},
            {**base_valid, "checkout_status": "clean", "git_sha": None},
            {**base_valid, "checkout_status": "dirty", "git_dirty": False},
            {**base_valid, "checkout_status": "dirty", "git_sha": None},
            {**base_valid, "checkout_status": "unverifiable", "git_dirty": False, "git_sha": None},
            {**base_valid, "checkout_status": "unverifiable", "git_dirty": None, "git_sha": "d" * 40},
            {**base_valid, "checkout_status": "unknown_state"},
            {**base_valid, "schema": "phonelab.runtime-provenance.v999"},
            {**base_valid, "executable_path_sha256": "not-sha256"},
            {**base_valid, "package_root_sha256": "A" * 64},
            {**base_valid, "git_sha": "ABCDEF" + "1"},
            {**base_valid, "git_sha": ""},
            {**base_valid, "git_sha": "not-hex-sha"},
            {**base_valid, "safe_path_isolated": "yes"},
            {**base_valid, "executable_name": 123},
        ]
        plain = build_session_receipt(workload="w", variant="A")
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_runtime_provenance(bad)
                tampered = dict(plain)
                tampered["runtime_provenance"] = bad
                with self.assertRaises(ValueError):
                    validate_session_receipt(tampered)

    def test_abba_slot_gates_distinguish_gap_detected_vs_fault_detected(self) -> None:
        # 1. Real diff_fault_snapshots reboot/gap -> status == "GAP_DETECTED", total_new_faults == 0
        before = _clean_fault_snap(tail_start_s=10.0, tail_end_s=12.0)
        after_gap = _clean_fault_snap(tail_start_s=1.0, tail_end_s=3.0)
        after_gap["kernel"]["boot_id"] = "boot-2"
        before["kernel"]["boot_id"] = "boot-1"
        gap_diff = diff_fault_snapshots(before, after_gap)
        self.assertEqual(gap_diff["status"], "GAP_DETECTED")
        self.assertFalse(gap_diff["clean"])
        self.assertEqual(gap_diff["total_new_faults"], 0)

        gap_slot = {
            "variant": "A",
            "metrics": {"duration_s": 10.0},
            "vitals": {},
            "faults": gap_diff,
            "gate_checks": {},
        }
        ok_gap, reason_gap = _check_slot_gates(gap_slot, metric="duration_s", gate_spec={"require_clean_faults": True})
        self.assertFalse(ok_gap)
        self.assertEqual(reason_gap, "gate_failed:invalid_evidence_gap")

        # 2. Custom invalid_evidence=True without FAULTS_DETECTED -> gate_failed:invalid_evidence_gap
        invalid_slot = {
            "variant": "B",
            "metrics": {"duration_s": 10.0},
            "vitals": {},
            "faults": {"clean": False, "invalid_evidence": True},
            "gate_checks": {},
        }
        ok_inv, reason_inv = _check_slot_gates(invalid_slot, metric="duration_s", gate_spec={"require_clean_faults": True})
        self.assertFalse(ok_inv)
        self.assertEqual(reason_inv, "gate_failed:invalid_evidence_gap")

        # 3. Real FAULTS_DETECTED -> gate_failed:fault_detected
        after_fault = _clean_fault_snap(tail_start_s=10.0, tail_end_s=12.0)
        after_fault["logcat"]["matches"] = [{"category": "native_signal", "line": "SIGSEGV"}]
        after_fault["logcat"]["counts"] = {"native_signal": 1}
        fault_slot = build_abba_slot_from_artifacts(
            "B",
            vitals_samples=[_sample(0.0), _sample(8.0)],
            before_faults=before,
            after_faults=after_fault,
        )
        ok_flt, reason_flt = _check_slot_gates(fault_slot, metric="duration_s", gate_spec={"require_clean_faults": True})
        self.assertFalse(ok_flt)
        self.assertEqual(reason_flt, "gate_failed:fault_detected")

        # 4. End-to-end evaluate_abba_blocks records both exclusion reasons separately
        clean_slot_a = build_abba_slot_from_artifacts(
            "A",
            vitals_samples=[_sample(0.0), _sample(10.0)],
            before_faults=before,
            after_faults=_clean_fault_snap(tail_start_s=10.0, tail_end_s=12.0),
        )
        report = evaluate_abba_blocks(
            [
                {
                    "block_index": 0,
                    "pattern": "ABBA",
                    "slots": [clean_slot_a, fault_slot, gap_slot, clean_slot_a],
                }
            ]
        )
        reasons = {ex["reason"] for ex in report["exclusions"]}
        self.assertIn("gate_failed:fault_detected", reasons)
        self.assertIn("gate_failed:invalid_evidence_gap", reasons)


if __name__ == "__main__":
    unittest.main()
