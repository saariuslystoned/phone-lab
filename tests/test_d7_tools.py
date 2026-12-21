"""Tests for D7 tooling: `gen_agent_guide.py`, `lint_raw_adb.py`, and doc link integrity."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GEN_SCRIPT = REPO_ROOT / "tools" / "gen_agent_guide.py"
LINT_SCRIPT = REPO_ROOT / "tools" / "lint_raw_adb.py"
AGENT_GUIDE = REPO_ROOT / "docs" / "agent-guide.md"
WORKFLOW_RECIPES = REPO_ROOT / "docs" / "workflow-recipes.md"

_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)#]+)(?:#[^)]*)?\)")


class AgentGuideGeneratorTests(unittest.TestCase):
    def test_agent_guide_matches_registry_with_zero_drift(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(GEN_SCRIPT), "--check"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("0 drift", proc.stdout)

    def test_agent_guide_check_detects_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            drifted = Path(tmp) / "agent-guide.md"
            drifted.write_text("# stale\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(GEN_SCRIPT), "--output", str(drifted), "--check"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("drift", proc.stderr)

    def test_agent_guide_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "g1.md"
            out2 = Path(tmp) / "g2.md"
            for out in (out1, out2):
                proc = subprocess.run(
                    [sys.executable, str(GEN_SCRIPT), "--output", str(out)],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(out1.read_text(encoding="utf-8"), out2.read_text(encoding="utf-8"))

    def test_docs_relative_markdown_links_exist(self) -> None:
        for doc in (AGENT_GUIDE, WORKFLOW_RECIPES):
            self.assertTrue(doc.is_file(), f"missing doc: {doc}")
            text = doc.read_text(encoding="utf-8")
            for match in _MD_LINK_RE.finditer(text):
                target = match.group(1).strip()
                if not target or target.startswith(("http://", "https://", "mailto:")):
                    continue
                resolved = (doc.parent / target).resolve()
                self.assertTrue(resolved.exists(), f"broken link {target!r} in {doc.name}")


class RawAdbLintTests(unittest.TestCase):
    def _run_lint(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(LINT_SCRIPT), *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )

    def test_warning_only_exits_zero_and_strict_exits_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "sample.sh"
            sample.write_text("#!/bin/sh\nadb shell input tap 10 20\n", encoding="utf-8")

            warn = self._run_lint("--root", tmp)
            self.assertEqual(warn.returncode, 0, warn.stderr + warn.stdout)
            self.assertIn("warning:", warn.stderr)
            self.assertIn("1 warning(s)", warn.stdout)

            strict = self._run_lint("--root", tmp, "--strict")
            self.assertEqual(strict.returncode, 1)
            self.assertIn("raw_adb", strict.stderr)

    def test_exemptions_and_readonly_exceptions_pass_strict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "ok.sh"
            script.write_text(
                "\n".join(
                    [
                        "#!/bin/sh",
                        "adb devices",
                        "adb version",
                        "adb shell getprop ro.build.version.release  # phonelab: allow-raw-adb",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            doc = Path(tmp) / "notes.md"
            doc.write_text(
                "Do not bypass active leases with unscoped raw `adb`.\n"
                "Avoid calling foreign ADB servers.\n",
                encoding="utf-8",
            )
            proc = self._run_lint("--root", tmp, "--strict", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["warning_count"], 0)
            self.assertGreaterEqual(payload["exempted_count"], 3)

    def test_python_subprocess_raw_adb_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pyf = Path(tmp) / "bad.py"
            pyf.write_text(
                'import subprocess\nsubprocess.run(["adb", "shell", "ls"])\n',
                encoding="utf-8",
            )
            proc = self._run_lint("--root", tmp, "--strict", "--json")
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["warning_count"], 1)
            self.assertEqual(payload["warnings"][0]["rule"], "raw_adb_subprocess")


if __name__ == "__main__":
    unittest.main()
