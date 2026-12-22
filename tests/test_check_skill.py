"""Tests for canonical `skills/phone-lab/`, `tools/check_skill.py`, foreign-dir installs (D21),
offline D22 scenarios, and the frozen D23 routing prompt corpus.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from phonelab.__main__ import build_parser  # noqa: E402
from phonelab.evidence import (  # noqa: E402
    CLAIM_ACTIVE_RENDERER,
    CLAIM_LIBRARY_LOADED,
    TIER_NONE,
    VERDICT_UNAVAILABLE,
    evaluate_evidence,
)
from phonelab.handoff import (  # noqa: E402
    MAX_CONFIRMATION_ATTEMPTS,
    OWNER_HANDOFF_EXIT_CODE,
    VALID_HANDOFF_CODES,
    OwnerHandoff,
    confirm_once_or_handoff,
)
from phonelab.journal import (  # noqa: E402
    apply_journaled_mutation,
    open_session_journal,
    restore_mutation_entries,
)
from phonelab.lock import LockError, acquire_lock, lock_status  # noqa: E402
from phonelab.receipts import evaluate_abba_blocks, plan_abba_schedule  # noqa: E402
from phonelab.registry import CliParseError, parse_cli  # noqa: E402
from tools import check_skill, gen_agent_guide  # noqa: E402

CORPUS_PATH = REPO_ROOT / "tests" / "fixtures" / "skill_routing_prompts.json"


def setUpModule():
    # CLI subprocesses inherit this: never append to the live invocation log.
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"PHONELAB_METRICS_PATH": ""}))


def _copy_minimal_repo(dst: Path) -> None:
    """Copy only the files required for `check_skill.validate_repo` into `dst`."""
    shutil.copytree(REPO_ROOT / "skills", dst / "skills")
    shutil.copytree(REPO_ROOT / "docs", dst / "docs")
    shutil.copy2(REPO_ROOT / "AGENTS.md", dst / "AGENTS.md")
    shutil.copy2(REPO_ROOT / "README.md", dst / "README.md")


def _rules(violations: list[check_skill.SkillViolation]) -> set[str]:
    return {v.rule for v in violations}


class SkillValidatorLiveTests(unittest.TestCase):
    def test_live_repo_passes_non_mutating_validator(self) -> None:
        violations = check_skill.validate_repo(REPO_ROOT)
        self.assertEqual(violations, [], "\n".join(v.format() for v in violations))

    def test_validator_cli_passes(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "check_skill.py"), "--json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["violation_count"], 0)

    def test_repeated_generation_is_byte_identical(self) -> None:
        out1, errs1 = gen_agent_guide.render_all_targets(REPO_ROOT)
        out2, errs2 = gen_agent_guide.render_all_targets(REPO_ROOT)
        self.assertEqual(errs1, [])
        self.assertEqual(errs2, [])
        self.assertEqual(out1, out2)

    def test_skill_payload_sizes_within_budgets(self) -> None:
        total = 0
        for rel in check_skill.EXPECTED_SKILL_FILES:
            raw = (REPO_ROOT / rel).read_bytes()
            text = raw.decode("utf-8")
            total += len(raw)
            if rel == check_skill.SKILL_MD_REL:
                self.assertLessEqual(len(text.splitlines()), 119)
                self.assertLessEqual(len(raw), 6144)
            else:
                self.assertLessEqual(len(text.splitlines()), 300)
                self.assertLessEqual(len(raw), 16 * 1024)
        self.assertLessEqual(total, 64 * 1024)


class SkillValidatorNegativeFixturesTests(unittest.TestCase):
    def _with_repo(self):
        return tempfile.TemporaryDirectory()

    def test_missing_reference_file_fails(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            (root / "skills" / "phone-lab" / "references" / "workflows.md").unlink()
            viols = check_skill.validate_repo(root)
            self.assertIn("layout_missing_file", _rules(viols))

    def test_extra_file_and_extra_skill_dir_fail(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            (root / "skills" / "phone-lab" / "EXTRA.md").write_text("extra\n", encoding="utf-8")
            (root / "skills" / "other-skill").mkdir()
            viols = check_skill.validate_repo(root)
            rules = _rules(viols)
            self.assertIn("layout_extra_file", rules)
            self.assertIn("layout_extra_skill_dir", rules)

    def test_nested_reference_dir_fails(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            nested = root / "skills" / "phone-lab" / "references" / "sub"
            nested.mkdir()
            (nested / "notes.md").write_text("nope\n", encoding="utf-8")
            viols = check_skill.validate_repo(root)
            self.assertIn("layout_nested_dir", _rules(viols))

    def test_executable_bit_fails(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            target = root / "skills" / "phone-lab" / "SKILL.md"
            target.chmod(target.stat().st_mode | stat.S_IXUSR)
            viols = check_skill.validate_repo(root)
            self.assertIn("layout_executable_bit", _rules(viols))

    def test_internal_symlink_fails(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            link = root / "skills" / "phone-lab" / "references" / "alias.md"
            link.symlink_to("commands.md")
            viols = check_skill.validate_repo(root)
            self.assertIn("layout_symlink", _rules(viols))

    def test_crlf_and_bom_and_invalid_utf8_fail(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            wf = root / "skills" / "phone-lab" / "references" / "workflows.md"
            wf.write_bytes(b"\xef\xbb\xbf" + wf.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8"))
            cmd = root / "skills" / "phone-lab" / "references" / "commands.md"
            cmd.write_bytes(b"\xff\xfeinvalid")
            viols = check_skill.validate_repo(root)
            rules = _rules(viols)
            self.assertIn("encoding_bom", rules)
            self.assertIn("encoding_crlf", rules)
            self.assertIn("encoding_utf8", rules)

    def test_frontmatter_violations_fail(self) -> None:
        p = "skills/phone-lab/SKILL.md"
        # Missing frontmatter
        _, v = check_skill.parse_strict_frontmatter(p, "# phone-lab\n")
        self.assertIn("frontmatter_missing", _rules(v))
        # Extra key
        _, v = check_skill.parse_strict_frontmatter(
            p,
            f'---\nname: phone-lab\ndescription: "{gen_agent_guide.SKILL_DESCRIPTION}"\nversion: 1\n---\n',
        )
        self.assertIn("frontmatter_syntax", _rules(v))
        # Wrong order
        _, v = check_skill.parse_strict_frontmatter(
            p,
            f'---\ndescription: "{gen_agent_guide.SKILL_DESCRIPTION}"\nname: phone-lab\n---\n',
        )
        self.assertIn("frontmatter_order", _rules(v))
        # Unquoted description
        _, v = check_skill.parse_strict_frontmatter(
            p,
            f"---\nname: phone-lab\ndescription: {gen_agent_guide.SKILL_DESCRIPTION}\n---\n",
        )
        self.assertIn("frontmatter_description_unquoted", _rules(v))
        # Description drift
        _, v = check_skill.parse_strict_frontmatter(
            p,
            '---\nname: phone-lab\ndescription: "Changed description."\n---\n',
        )
        self.assertIn("frontmatter_description_drift", _rules(v))
        # Over 1023 chars
        long_desc = "a" * 1030
        _, v = check_skill.parse_strict_frontmatter(
            p,
            f'---\nname: phone-lab\ndescription: "{long_desc}"\n---\n',
        )
        self.assertIn("frontmatter_description_length", _rules(v))

    def test_size_budget_overflows_report_exact_limit(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            skill_md = root / "skills" / "phone-lab" / "SKILL.md"
            skill_md.write_text(skill_md.read_text(encoding="utf-8") + ("\n" * 130) + ("x" * 7000), encoding="utf-8")
            ref_md = root / "skills" / "phone-lab" / "references" / "commands.md"
            ref_md.write_text(ref_md.read_text(encoding="utf-8") + ("\n" * 310) + ("y" * 20000), encoding="utf-8")
            # Blow total cap over 64 KiB
            ev_md = root / "skills" / "phone-lab" / "references" / "evidence-benchmarks.md"
            ev_md.write_text(ev_md.read_text(encoding="utf-8") + ("z" * 45000), encoding="utf-8")
            viols = check_skill.validate_repo(root)
            rules = _rules(viols)
            self.assertIn("budget_skill_lines", rules)
            self.assertIn("budget_skill_bytes", rules)
            self.assertIn("budget_ref_lines", rules)
            self.assertIn("budget_ref_bytes", rules)
            self.assertIn("budget_total_bytes", rules)

    def test_safety_block_drift_in_skill_md_and_agents_md(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            skill_md = root / "skills" / "phone-lab" / "SKILL.md"
            skill_md.write_text(
                skill_md.read_text(encoding="utf-8").replace("PL-SAFE-01", "PL-SAFE-99", 1),
                encoding="utf-8",
            )
            agents_md = root / "AGENTS.md"
            agents_md.write_text(
                agents_md.read_text(encoding="utf-8").replace("Ask when target or workload authority", "Tampered wording", 1),
                encoding="utf-8",
            )
            viols = check_skill.validate_repo(root)
            flagged = [v for v in viols if v.rule == "safety_block_mismatch"]
            flagged_paths = {v.path for v in flagged}
            self.assertEqual(flagged_paths, {"skills/phone-lab/SKILL.md", "AGENTS.md"})

    def test_missing_and_duplicate_markers_fail(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            wf_doc = root / "docs" / "workflow-recipes.md"
            text = wf_doc.read_text(encoding="utf-8")
            wf_doc.write_text(text.replace("<!-- BEGIN:SAFETY_CONTRACT -->", ""), encoding="utf-8")
            viols = check_skill.validate_repo(root)
            self.assertIn("markers_invalid", _rules(viols))

        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            wf_doc = root / "docs" / "workflow-recipes.md"
            text = wf_doc.read_text(encoding="utf-8")
            wf_doc.write_text(
                text.replace(
                    "<!-- BEGIN:SKILL_WORKFLOWS -->",
                    "<!-- BEGIN:SKILL_WORKFLOWS -->\n<!-- BEGIN:SKILL_WORKFLOWS -->",
                ),
                encoding="utf-8",
            )
            viols = check_skill.validate_repo(root)
            self.assertIn("markers_invalid", _rules(viols))

    def test_broken_escaping_absolute_anchor_links_and_orphan_ref_fail(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            skill_md = root / "skills" / "phone-lab" / "SKILL.md"
            txt = skill_md.read_text(encoding="utf-8")
            # Remove one ref link to create an orphan reference
            txt = txt.replace("[references/commands.md](references/commands.md)", "`commands.md`")
            txt += (
                "\n[missing](references/nope.md)\n"
                "[escape](../../docs/agent-guide.md)\n"
                "[abs](/etc/passwd)\n"
                "[anchor](references/workflows.md#does-not-exist)\n"
                "[bs](references\\commands.md)\n"
            )
            skill_md.write_text(txt, encoding="utf-8")
            viols = check_skill.validate_repo(root)
            rules = _rules(viols)
            self.assertIn("orphan_reference", rules)
            self.assertIn("link_broken", rules)
            self.assertIn("link_escaping", rules)
            self.assertIn("link_absolute", rules)
            self.assertIn("link_broken_anchor", rules)
            self.assertIn("link_backslash", rules)

    def test_registry_coverage_fingerprint_and_count_fail(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            cmd_md = root / "skills" / "phone-lab" / "references" / "commands.md"
            text = cmd_md.read_text(encoding="utf-8")
            text = text.replace("`inventory`", "`invent_removed`")
            payload = __import__("phonelab.registry", fromlist=["build_describe_payload"]).build_describe_payload(
                build_parser(raise_on_error=True)
            )
            text = text.replace(f"**{payload['command_count']}**", "**0**")
            text = text.replace(gen_agent_guide.compute_describe_fingerprint(payload), "0" * 64)
            cmd_md.write_text(text, encoding="utf-8")
            viols = check_skill.validate_repo(root)
            rules = _rules(viols)
            self.assertIn("registry_coverage", rules)
            self.assertIn("registry_command_count", rules)
            self.assertIn("registry_fingerprint", rules)
            self.assertIn("generated_drift", rules)

    def test_cli_invalid_syntax_and_raw_adb_in_lock_run_and_shell_wrapper_fail(self) -> None:
        parser = build_parser(raise_on_error=True)
        code = "\n".join(
            [
                "python3 -P -m phonelab inventory --no-such-flag",
                "python3 -P -m phonelab lock run --device <alias> -- adb shell input tap 1 2",
                'python3 -P -m phonelab lock run --device <alias> -- sh -c "adb push foo /sdcard/foo"',
                'bash -c "adb logcat -d"',
                "adb shell screencap -p /sdcard/out.png",
            ]
        )
        viols = check_skill.validate_shell_command_block("skills/phone-lab/references/workflows.md", code, parser)
        cli_viols = [v for v in viols if v.rule == "cli_invalid_syntax"]
        adb_viols = [v for v in viols if v.rule == "raw_adb_executable"]
        self.assertEqual(len(cli_viols), 1)
        self.assertEqual(len(adb_viols), 4, "\n".join(v.format() for v in adb_viols))

    def test_retired_skill_link_fails_while_plain_note_allowed(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            # Plain text retirement record in docs/feature-map.md already passes
            self.assertNotIn("retired_skill_link", _rules(check_skill.validate_repo(root)))
            readme = root / "README.md"
            readme.write_text(
                readme.read_text(encoding="utf-8") + "\nSee [old](skills/phone-lab-verify/SKILL.md)\n",
                encoding="utf-8",
            )
            viols = check_skill.validate_repo(root)
            self.assertIn("retired_skill_link", _rules(viols))

    def test_synthetic_cleanroom_and_private_ref_violations_fail(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            wf = root / "skills" / "phone-lab" / "references" / "workflows.md"
            synth_path = "/" + "Users" + "/alice/private"
            synth_priv = "https://github.com/example-private/internal-repo"
            wf.write_text(
                wf.read_text(encoding="utf-8")
                + f"\nPath: {synth_path}\n"
                + f"Private: {synth_priv}\n",
                encoding="utf-8",
            )
            viols = check_skill.validate_repo(root)
            clean_viols = [v for v in viols if v.rule == "cleanroom_violation"]
            self.assertGreaterEqual(len(clean_viols), 2, "\n".join(v.format() for v in clean_viols))

    def test_skill_md_pattern_count_limit_fails(self) -> None:
        with self._with_repo() as tmp:
            root = Path(tmp)
            _copy_minimal_repo(root)
            skill_md = root / "skills" / "phone-lab" / "SKILL.md"
            skill_md.write_text(
                skill_md.read_text(encoding="utf-8").replace(
                    "```bash\npython3 -P -m phonelab --describe",
                    "```bash\npython3 -P -m phonelab --describe\npython3 -P -m phonelab inventory --json",
                ),
                encoding="utf-8",
            )
            viols = check_skill.validate_repo(root)
            self.assertIn("skill_pattern_count", _rules(viols))


class ForeignDirectoryInstallTests(unittest.TestCase):
    def _make_decoy(self, foreign_dir: Path) -> None:
        decoy = foreign_dir / "phonelab"
        decoy.mkdir(parents=True)
        (decoy / "__init__.py").write_text("", encoding="utf-8")
        (decoy / "__main__.py").write_text(
            'import sys; print("DECOY_LOADED"); sys.exit(99)\n',
            encoding="utf-8",
        )

    def test_copied_and_symlinked_install_in_dir_with_spaces_and_decoy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            foreign = base / "foreign app dir"
            foreign.mkdir()
            self._make_decoy(foreign)

            hostile_py = base / "hostile path"
            hostile_py.mkdir()
            self._make_decoy(hostile_py)

            skill_root = base / "harness skills"
            skill_root.mkdir()
            copied = skill_root / "phone-lab-copy"
            symlinked = skill_root / "phone-lab"
            shutil.copytree(REPO_ROOT / "skills" / "phone-lab", copied)
            symlinked.symlink_to(REPO_ROOT / "skills" / "phone-lab")

            # Both copied and symlinked installs resolve all local references without repo docs
            for inst in (copied, symlinked):
                self.assertTrue((inst / "SKILL.md").is_file())
                for ref_name in ("commands.md", "workflows.md", "sessions-handoffs.md", "evidence-benchmarks.md"):
                    self.assertTrue((inst / "references" / ref_name).is_file())

            # Plain python3 -m phonelab demonstrates why cwd decoy is dangerous
            plain_env = dict(os.environ)
            plain_env["PYTHONPATH"] = str(REPO_ROOT)
            plain = subprocess.run(
                [sys.executable, "-m", "phonelab", "--describe"],
                cwd=str(foreign),
                env=plain_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(plain.returncode, 99)
            self.assertIn("DECOY_LOADED", plain.stdout)

            # Safe-path (-P) with real install ignores decoy in cwd
            safe_env = dict(os.environ)
            safe_env["PYTHONPATH"] = str(REPO_ROOT)
            safe = subprocess.run(
                [sys.executable, "-P", "-m", "phonelab", "--describe"],
                cwd=str(foreign),
                env=safe_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(safe.returncode, 0, safe.stderr + safe.stdout)
            desc = json.loads(safe.stdout)
            self.assertEqual(desc["schema"], "phonelab.cli-schema.v1")

            # Isolated (-I) defeats hostile PYTHONPATH and PYTHONHOME + decoy in cwd
            iso_env = dict(os.environ)
            iso_env["PYTHONPATH"] = str(hostile_py)
            iso_env["PYTHONHOME"] = str(hostile_py)
            # Isolated mode ignores PYTHONPATH, so verify startup cannot load the decoy
            iso = subprocess.run(
                [sys.executable, "-I", "-c", "import sys; print(sys.flags.isolated)"],
                cwd=str(foreign),
                env=iso_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(iso.returncode, 0, iso.stderr)
            self.assertEqual(iso.stdout.strip(), "1")
            self.assertNotIn("DECOY_LOADED", iso.stdout)

            # PHONE_LAB_ROOT checkout fallback with -P preserves caller cwd and blocks decoy
            out_file = foreign / "relative output.txt"
            script = (
                f'PHONE_LAB_ROOT="{REPO_ROOT}"; '
                f'TRUSTED_PYTHON="{sys.executable}"; '
                'PYTHONPATH="$PHONE_LAB_ROOT" "$TRUSTED_PYTHON" -P -m phonelab --describe > "relative output.txt"'
            )
            sub = subprocess.run(
                ["sh", "-c", script],
                cwd=str(foreign),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sub.returncode, 0, sub.stderr)
            self.assertTrue(out_file.is_file())
            self.assertEqual(json.loads(out_file.read_text(encoding="utf-8"))["schema"], "phonelab.cli-schema.v1")

            # Subshell cd fallback with pre-resolved caller-relative output path
            out_sub = foreign / "subshell output.txt"
            script_sub = (
                f'PHONE_LAB_ROOT="{REPO_ROOT}"; '
                f'TRUSTED_PYTHON="{sys.executable}"; '
                'OUT="$(pwd)/subshell output.txt"; '
                '(cd "$PHONE_LAB_ROOT" && "$TRUSTED_PYTHON" -m phonelab --describe > "$OUT")'
            )
            sub2 = subprocess.run(
                ["sh", "-c", script_sub],
                cwd=str(foreign),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sub2.returncode, 0, sub2.stderr)
            self.assertTrue(out_sub.is_file())
            self.assertEqual(json.loads(out_sub.read_text(encoding="utf-8"))["schema"], "phonelab.cli-schema.v1")

            # cwd-sensitive workload check: -P preserves caller cwd while running from foreign dir
            cwd_check = subprocess.run(
                [sys.executable, "-P", "-c", "import os; print(os.getcwd())"],
                cwd=str(foreign),
                env=safe_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(Path(cwd_check.stdout.strip()).resolve(), foreign.resolve())

            # Missing runtime fails cleanly without falling back
            with self.assertRaises(FileNotFoundError):
                subprocess.run(
                    ["/nonexistent/path/python3-missing", "-P", "-m", "phonelab", "--describe"],
                    cwd=str(foreign),
                    capture_output=True,
                    text=True,
                    check=False,
                )


class OfflineScenarioD22Tests(unittest.TestCase):
    def test_conflicting_selectors_rejected(self) -> None:
        parser = build_parser(raise_on_error=True)
        with self.assertRaises(CliParseError):
            parse_cli(parser, ["--device", "lab-alpha", "--model", "Test Phone", "inventory"])

    def test_busy_lease_blocks_second_owner_and_reports_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            acquired = acquire_lock(
                "lab-alpha",
                owner="owner-a",
                ttl_s=60.0,
                lock_dir=lock_dir,
                pid=os.getpid(),
                host="test-host",
            )
            self.assertEqual(acquired["owner"], "owner-a")
            self.assertEqual(acquired["generation"], 1)
            st = lock_status("lab-alpha", lock_dir=lock_dir, local_host="test-host")
            self.assertTrue(st["locked"])
            with self.assertRaises(LockError):
                acquire_lock(
                    "lab-alpha",
                    owner="owner-b",
                    ttl_s=60.0,
                    lock_dir=lock_dir,
                    pid=os.getpid(),
                    host="test-host",
                )

    def test_owner_edit_preserved_during_journal_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            state = {"brightness": "120"}

            def _read(_adb, spec) -> str:
                return state[spec.kind]

            def _write(_adb, spec, val: str) -> None:
                state[spec.kind] = str(val)

            lease = acquire_lock(
                "lab-alpha",
                owner="owner-a",
                ttl_s=60.0,
                lock_dir=lock_dir,
                pid=os.getpid(),
                host="test-host",
                session=True,
                journal_role="lab",
                identity_probe=lambda _adb: {"device_key": "lab-alpha", "boot_id": "boot-1"},
                value_reader=_read,
                value_writer=_write,
            )
            journal_id = lease["session_journal_id"]
            entry = apply_journaled_mutation(
                None,
                "brightness",
                "200",
                device="lab-alpha",
                owner="owner-a",
                token=lease["lease_token"],
                generation=lease["generation"],
                journal_id=journal_id,
                lock_dir=lock_dir,
                storage_probe=lambda: 200 * 1024 * 1024,
                thermal_probe=lambda: {"battery_temp_c": 30.0, "thermal_status": 0},
                value_reader=_read,
                value_writer=_write,
            )
            self.assertEqual(state["brightness"], "200")
            # Simulate human owner edit
            state["brightness"] = "75"
            with self.assertRaises(OwnerHandoff) as ctx:
                restore_mutation_entries(
                    "lab-alpha",
                    [entry["op_id"]],
                    journal_id=journal_id,
                    lock_dir=lock_dir,
                    value_reader=_read,
                    value_writer=_write,
                )
            self.assertEqual(ctx.exception.code, "WAIT_RESTORE")
            self.assertEqual(ctx.exception.exit_code, OWNER_HANDOFF_EXIT_CODE)
            self.assertEqual(state["brightness"], "75")

    def test_quarantined_lease_reports_status_and_blocks_acquire(self) -> None:
        from phonelab.lock import _aux_paths_for, _paths_for, _persist_quarantine_direct

        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lock_dir.mkdir(parents=True)
            meta_path, _, _, quarantine_path = _paths_for(lock_dir, "lab-alpha")
            token_path, _, _ = _aux_paths_for(lock_dir, "lab-alpha")
            _persist_quarantine_direct(
                key="lab-alpha",
                meta_path=meta_path,
                token_path=token_path,
                quarantine_path=quarantine_path,
                reason="unresolved workload after crash",
                holder={"owner": "owner-a", "generation": 1, "host": "test-host"},
            )
            st = lock_status("lab-alpha", lock_dir=lock_dir, local_host="test-host")
            self.assertTrue(st["quarantined"])
            with self.assertRaises(LockError):
                acquire_lock(
                    "lab-alpha",
                    owner="owner-b",
                    ttl_s=60.0,
                    lock_dir=lock_dir,
                    pid=os.getpid(),
                    host="test-host",
                )

    def test_all_six_handoffs_and_max_one_retry(self) -> None:
        expected = {
            "WAIT_UNLOCK",
            "WAIT_AUTH",
            "WAIT_USB_REPLUG",
            "WAIT_RSA",
            "WAIT_SETUP_WIZARD",
            "WAIT_RESTORE",
        }
        self.assertEqual(set(VALID_HANDOFF_CODES), expected)
        self.assertEqual(MAX_CONFIRMATION_ATTEMPTS, 1)
        for code in VALID_HANDOFF_CODES:
            calls = {"n": 0}

            def _probe() -> bool:
                calls["n"] += 1
                return False

            with self.assertRaises(OwnerHandoff) as ctx:
                confirm_once_or_handoff(_probe, code=code, device="lab-alpha", max_attempts=5)
            self.assertEqual(calls["n"], 1)
            self.assertEqual(ctx.exception.exit_code, OWNER_HANDOFF_EXIT_CODE)
            payload = ctx.exception.to_payload()
            self.assertEqual(payload["handoff_code"], code)
            self.assertEqual(payload["exit_code"], 20)

    def test_inconclusive_evidence_never_upgrades_to_verified(self) -> None:
        res_strict = evaluate_evidence(
            package="com.example.app",
            lib_pattern="libdriver.so",
            claim=CLAIM_LIBRARY_LOADED,
            denied=True,
            denial_reason="non-root access denied",
            best_effort=False,
        )
        self.assertEqual(res_strict["verdict"], VERDICT_UNAVAILABLE)
        self.assertEqual(res_strict["evidence_tier"], TIER_NONE)
        self.assertFalse(res_strict["verified"])
        self.assertNotEqual(res_strict["exit_code"], 0)

        res_best = evaluate_evidence(
            package="com.example.app",
            lib_pattern="libdriver.so",
            claim=CLAIM_ACTIVE_RENDERER,
            denied=True,
            best_effort=True,
        )
        self.assertEqual(res_best["verdict"], VERDICT_UNAVAILABLE)
        self.assertFalse(res_best["verified"])
        self.assertEqual(res_best["exit_code"], 0)

    def test_single_abba_block_returns_insufficient_data(self) -> None:
        plan = plan_abba_schedule(block_count=1, seed=42)
        blocks = [
            {
                "block_index": b["block_index"],
                "pattern": b["pattern"],
                "slots": [
                    {
                        "slot_index": s["slot_index"],
                        "variant": s["variant"],
                        "metrics": {"duration_s": 10.0 if s["variant"] == "A" else 9.0},
                        "gate_checks": {"unplugged": True, "max_soc_c": 50.0, "clean_faults": True},
                    }
                    for s in b["slots"]
                ],
            }
            for b in plan
        ]
        report = evaluate_abba_blocks(blocks, metric="duration_s")
        self.assertEqual(report["status"], "insufficient_data")
        self.assertFalse(report["confidence_available"])
        self.assertIsNone(report["summary"])


class FrozenD23CorpusTests(unittest.TestCase):
    def test_corpus_structure_and_counts(self) -> None:
        data = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "phonelab.skill-routing-corpus.v1")
        self.assertEqual(data["status"], "frozen_pending_runs")
        prompts = data["prompts"]
        self.assertEqual(len(prompts), 20)
        positives = [p for p in prompts if p["expected_activate"] is True]
        negatives = [p for p in prompts if p["expected_activate"] is False]
        self.assertEqual(len(positives), 12)
        self.assertEqual(len(negatives), 8)
        ids = [p["id"] for p in prompts]
        self.assertEqual(len(ids), len(set(ids)))


if __name__ == "__main__":
    unittest.main()
