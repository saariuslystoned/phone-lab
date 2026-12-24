"""Contract tests for `docs/recipes/` and `tools/check_recipes.py`."""
from __future__ import annotations

import contextlib
import copy
import datetime as dt
import importlib
import io
import json
import re
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from phonelab.__main__ import build_parser  # noqa: E402
from phonelab.registry import build_describe_payload, verify_typed_spec_parity  # noqa: E402
from tools import check_recipes, check_skill, gen_agent_guide  # noqa: E402

RECIPES_DIR = REPO_ROOT / "docs" / "recipes"
NOW = dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)
OPERATIONS = {
    "vitals", "journal", "receipts", "evidence", "driver_stats", "telemetry", "faults",
    "capture", "record", "staging", "ssim", "devices", "lock",
}


class RecipeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.recipes = check_recipes.load_json(RECIPES_DIR / "recipes.json")
        cls.schema = check_recipes.load_json(RECIPES_DIR / "recipes.schema.json")
        cls.parser = build_parser(raise_on_error=True)
        cls.payload = build_describe_payload(cls.parser)
        cls.registry = {c["command"]: c for c in cls.payload["commands"]}

    def _errors_after(self, mutate) -> str:
        changed = copy.deepcopy(self.recipes)
        mutate(changed)
        return "\n".join(check_recipes.validate_recipes(changed, self.schema))

    def _op(self, recipes, op_id):
        return next(op for op in recipes["operations"] if op["id"] == op_id)

    def _commands(self):
        for op in self.recipes["operations"]:
            for cmd in op["commands"]:
                yield op, cmd

    def test_live_recipes_are_valid_and_complete(self) -> None:
        self.assertEqual(check_recipes.validate_recipes(self.recipes, self.schema), [])
        self.assertEqual({op["id"] for op in self.recipes["operations"]}, OPERATIONS)

    def test_command_catalog_is_unchanged(self) -> None:
        self.assertEqual(self.payload["command_count"], 47)
        self.assertEqual(verify_typed_spec_parity(self.parser), [])

    def test_commands_and_examples_match_the_cli(self) -> None:
        for op, cmd in self._commands():
            with self.subTest(operation=op["id"], command=cmd["command"]):
                spec = self.registry[cmd["command"]]
                violations = check_skill.validate_shell_command_block("recipes.json", cmd["example"], self.parser)
                self.assertEqual([v.format() for v in violations], [])
                own_args = cmd["example"].split(" -- ")[0]
                self.assertIn(f" {cmd['command']} ", own_args)
                self.assertEqual(cmd["lease"] == "none", not spec["uses_lock"])

    def test_library_entry_points_exist(self) -> None:
        for op in self.recipes["operations"]:
            for dotted in op["library"]:
                module, _, name = dotted.rpartition(".")
                with self.subTest(entry_point=dotted):
                    self.assertTrue(callable(getattr(importlib.import_module(module), name)))

    def test_personal_role_never_gets_arbitrary_commands(self) -> None:
        passthrough = {n for n, spec in self.registry.items() if spec["passthrough_delimiter"]}
        self.assertLessEqual({"exec", "lock run"}, passthrough)
        self.assertLessEqual(passthrough, check_recipes.LAB_ONLY_COMMANDS)
        self.assertLessEqual(check_recipes.LAB_ONLY_COMMANDS, set(self.registry))
        for op, cmd in self._commands():
            if "personal" not in cmd["roles"]:
                continue
            with self.subTest(operation=op["id"], command=cmd["command"]):
                self.assertNotIn(cmd["command"], check_recipes.LAB_ONLY_COMMANDS)
                tokens = shlex.split(cmd["example"])
                self.assertNotIn("--", tokens)
                self.assertNotIn("exec", tokens)
                # Personal devices get no mutating command except lease and journal management.
                if self.registry[cmd["command"]]["mutating"]:
                    self.assertTrue(cmd["command"].startswith("lock "))

    def test_validator_rejects_personal_role_on_lab_only_commands(self) -> None:
        for op_id, name in (("lock", "exec"), ("lock", "lock run"), ("vitals", "bench"), ("faults", "faults wrap")):
            def allow_personal(recipes, op_id=op_id, name=name):
                cmd = next(c for c in self._op(recipes, op_id)["commands"] if c["command"] == name)
                cmd["roles"] = ["personal", "lab"]
                cmd["role_enforcement"] = "none"

            with self.subTest(command=name):
                self.assertIn(f"`{name}` must not be available to role personal", self._errors_after(allow_personal))

        def smuggle_child_command(recipes):
            self._op(recipes, "capture")["commands"][0]["example"] += " -- true"

        self.assertIn("must not be available to role personal", self._errors_after(smuggle_child_command))

    def test_failure_policies_cover_registered_exit_codes(self) -> None:
        for op in self.recipes["operations"]:
            policy = op["failure_policy"]["exit_codes"]
            declared = {int(c) for cmd in op["commands"] for c in self.registry[cmd["command"]]["exit_codes"]} - {0}
            with self.subTest(operation=op["id"]):
                self.assertEqual({p["exit_code"] for p in policy if p["source"] == "registry"}, declared)
                self.assertFalse({p["exit_code"] for p in policy if p["source"] == "handler"} & declared)

    def test_incomplete_recipes_are_rejected(self) -> None:
        for field in ("allowed_roles", "required_artifacts", "failure_policy", "commands"):
            with self.subTest(field=field):
                errors = self._errors_after(lambda r, f=field: r["operations"][0].pop(f))
                self.assertIn(f"missing required field '{field}'", errors)
        self.assertIn("$.operations", self._errors_after(lambda r: r["operations"].pop()))
        self.assertIn(
            "exactly once",
            self._errors_after(lambda r: r["operations"][0].update(id=r["operations"][1]["id"])),
        )

    def test_dispositions_stay_provisional(self) -> None:
        items = [i for c in self.recipes["clusters"] for i in c["items"]]
        self.assertEqual({i["disposition"] for i in items}, {"REUSE", "EXTEND", "PRIVATE", "UNRESOLVED"})
        self.assertEqual({i["retirement_status"] for i in items}, {"provisional_pending_replay"})
        self.assertIsNone(re.search(r"\d\s*(%|percent)", json.dumps(self.recipes["clusters"])))
        first = lambda r: r["clusters"][0]["items"][0]  # noqa: E731
        self.assertIn("must be", self._errors_after(lambda r: first(r).update(retirement_status="retired")))
        self.assertIn("related_operations", self._errors_after(lambda r: first(r).update(related_operations=[])))
        self.assertIn("must not claim coverage", self._errors_after(lambda r: first(r).update(disposition="UNRESOLVED")))

    def test_skill_carries_the_bypass_triggers(self) -> None:
        skill = (REPO_ROOT / check_skill.SKILL_MD_REL).read_text(encoding="utf-8")
        section = skill.split("## Do Not Bypass")[1].split("\n## ")[0]
        for raw in ("raw `adb`", "dumpsys thermalservice", "screencap", "screenrecord", "ad-hoc"):
            self.assertIn(raw, section)
        for trigger in self.recipes["negative_triggers"]:
            self.assertIn(trigger["reason"], section)
            for use in set(trigger["use"]) - {"a typed command"}:
                self.assertIn(use, self.registry)

    def test_generator_fails_on_invalid_recipes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            recipes, errors = check_recipes.load_recipes(tmp)
        self.assertEqual((recipes, errors), ({}, ["missing recipe input: recipes.json"]))
        outputs, errors = gen_agent_guide.render_all_targets(REPO_ROOT)
        self.assertEqual(errors, [])
        for op_id in OPERATIONS:
            self.assertIn(f"| `{op_id}` |", outputs["skills/phone-lab/references/workflows.md"])


class ProofManifestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = check_recipes.load_json(RECIPES_DIR / "proof-manifest.schema.json")
        cls.example = check_recipes.load_json(RECIPES_DIR / "proof-manifest.example.json")

    def _errors(self, now: dt.datetime = NOW, **changes) -> list[str]:
        manifest = copy.deepcopy(self.example)
        manifest["entries"][0].update(changes)
        return check_recipes.validate_manifest(manifest, self.schema, now=now)

    def test_valid_manifests_pass(self) -> None:
        self.assertEqual(self._errors(), [])
        self.assertEqual(self._errors(linked_issue="example-org/example-repo#7"), [])
        empty = {"schema": "phonelab.proof-manifest.v1", "entries": []}
        self.assertEqual(check_recipes.validate_manifest(empty, self.schema, now=NOW), [])

    def test_operations_match_the_recipes(self) -> None:
        self.assertEqual(set(self.schema["$defs"]["entry"]["properties"]["operation"]["enum"]), OPERATIONS)

    def test_every_field_is_required(self) -> None:
        fields = ("relative_path", "sha256", "operation", "reason", "linked_issue", "owner", "expiry")
        self.assertEqual(set(self.schema["$defs"]["entry"]["required"]), set(fields))
        for field in fields:
            manifest = copy.deepcopy(self.example)
            del manifest["entries"][0][field]
            with self.subTest(field=field):
                errors = check_recipes.validate_manifest(manifest, self.schema, now=NOW)
                self.assertEqual(errors, [f"$.entries[0]: missing required field '{field}'"])

    def test_malformed_values_are_rejected(self) -> None:
        cases = {
            "relative_path": ["", "/abs/x.py", "../x.py", "a/../x.py", "./x.py", "a//x.py", "a\\x.py", "C:/x.py", "*.py", "x.py\n"],
            "sha256": ["", "0" * 63, "A" * 64, "0" * 64 + "\n"],
            "operation": ["unknown", None],
            "reason": ["", "because", None],
            "linked_issue": ["", "123", "#0", "TODO", None],
            "owner": ["", " ", "someone@example.com", None],
            "expiry": ["", "never", None, 1, "2027-03-31", "2027-03-31T00:00:00", "2027-02-30T00:00:00Z"],
        }
        for field, values in cases.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    errors = self._errors(**{field: value})
                    self.assertEqual(len(errors), 1, errors)
                    self.assertIn(f"$.entries[0].{field}: ", errors[0])
        self.assertEqual(self._errors(note="extra"), ["$.entries[0]: has 1 unknown field(s)"])

    def test_expired_exceptions_are_rejected(self) -> None:
        expiry = dt.datetime(2027, 3, 31, tzinfo=dt.timezone.utc)
        expired = ["$.entries[0].expiry: exception has expired"]
        self.assertEqual(self._errors(now=expiry - dt.timedelta(seconds=1)), [])
        self.assertEqual(self._errors(now=expiry), expired)
        self.assertEqual(self._errors(now=expiry + dt.timedelta(days=1)), expired)

    def test_duplicate_entries_are_rejected(self) -> None:
        manifest = copy.deepcopy(self.example)
        manifest["entries"].append({**manifest["entries"][0], "owner": "other-owner"})
        errors = check_recipes.validate_manifest(manifest, self.schema, now=NOW)
        self.assertEqual(len(errors), 1)
        self.assertIn("duplicates an earlier entry", errors[0])

    def test_unsupported_schema_keyword_fails_closed(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported schema keyword"):
            check_recipes.schema_errors("x", {"type": "string", "not": {}}, {})

    def test_command_line_uses_the_real_clock_and_rejects_duplicate_keys(self) -> None:
        def run(text: str) -> tuple[int, str]:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "manifest.json"
                path.write_text(text, encoding="utf-8")
                err = io.StringIO()
                with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                    return check_recipes.main(["--manifest", str(path)]), err.getvalue()

        text = json.dumps(self.example)
        past, future = "2020-01-01T00:00:00Z", "9999-01-01T00:00:00Z"
        original = self.example["entries"][0]["expiry"]
        self.assertEqual(run(text.replace(original, future))[0], 0)
        code, err = run(text.replace(original, past))
        self.assertEqual(code, 1)
        self.assertIn("exception has expired", err)
        code, err = run(text.replace(f'"expiry": "{original}"', f'"expiry": "{past}", "expiry": "{future}"'))
        self.assertEqual(code, 1)
        self.assertIn("duplicate JSON key", err)


if __name__ == "__main__":
    unittest.main()
