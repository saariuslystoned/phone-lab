#!/usr/bin/env python3
"""Deterministic stdlib-only generator for `docs/agent-guide.md`, `AGENTS.md` safety block,
and the canonical `skills/phone-lab/` progressive-disclosure skill payload.

Usage:
    python3 tools/gen_agent_guide.py --write   # write all managed outputs
    python3 tools/gen_agent_guide.py --check   # verify all managed outputs without writing
    python3 tools/gen_agent_guide.py --output <path> [--check]  # legacy single-file agent guide mode
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from phonelab.__main__ import build_parser  # noqa: E402
from phonelab.evidence import (  # noqa: E402
    VALID_CLAIMS,
    VALID_EVIDENCE_TIERS,
    VALID_VERDICTS,
)
from phonelab.handoff import OWNER_HANDOFF_EXIT_CODE, VALID_HANDOFF_CODES  # noqa: E402
from phonelab.registry import build_describe_payload, verify_typed_spec_parity  # noqa: E402
from tools.check_recipes import load_recipes  # noqa: E402

DEFAULT_OUTPUT = REPO_ROOT / "docs" / "agent-guide.md"

SKILL_NAME = "phone-lab"
SKILL_DESCRIPTION = (
    "Drive, select, lease, capture, verify, benchmark, and recover Android lab devices "
    "through the phone-lab CLI. Use for connected-device operations, multi-display capture, "
    "UI driving, trail record/replay, session journals, lock reconcile, exit-20 WAIT_* owner "
    "handoffs, non-root evidence, session receipts, ABBA/BAAB paired benchmarks, explicit "
    "phone-lab CLI questions, or before using raw adb, "
    "dumpsys thermalservice, screencap, screenrecord, or an ad-hoc wrapper against a lab device. Do not use when no "
    "lab device is involved: Compose or layout editing, ordinary Android source changes, "
    "builds, or JVM-only tests."
)

# Exact 5-file payload under skills/phone-lab/ (D6)
SKILL_FILES: tuple[str, ...] = (
    "skills/phone-lab/SKILL.md",
    "skills/phone-lab/references/commands.md",
    "skills/phone-lab/references/workflows.md",
    "skills/phone-lab/references/sessions-handoffs.md",
    "skills/phone-lab/references/evidence-benchmarks.md",
)

MANAGED_TARGETS: tuple[str, ...] = (
    "docs/agent-guide.md",
    "AGENTS.md",
    *SKILL_FILES,
)

MARKER_SAFETY_CONTRACT = "SAFETY_CONTRACT"
MARKER_GENERATED_SAFETY = "GENERATED_SAFETY_CONTRACT"
MARKER_WORKFLOWS = "SKILL_WORKFLOWS"
MARKER_SESSIONS = "SKILL_SESSIONS_HANDOFFS"
MARKER_EVIDENCE = "SKILL_EVIDENCE_BENCHMARKS"

_DOC_TO_REF_MAP: dict[str, str] = {
    "agent-guide.md": "commands.md",
    "workflow-recipes.md": "workflows.md",
    "session-journals.md": "sessions-handoffs.md",
    "benchmark-recipe.md": "evidence-benchmarks.md",
}

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_BEGIN_RE_TMPL = r"<!--\s*BEGIN:{name}\s*-->"
_END_RE_TMPL = r"<!--\s*END:{name}\s*-->"


def _escape_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ").strip()


def _format_default(arg: dict[str, Any]) -> str:
    if "default" not in arg:
        return "—"
    default = arg["default"]
    if isinstance(default, bool):
        return f"`{str(default).lower()}`"
    if isinstance(default, list):
        return f"`{default}`"
    return f"`{default}`"


def _format_arg_name(arg: dict[str, Any]) -> str:
    if arg.get("positional"):
        return f"`<{arg['dest']}>`"
    flags = arg.get("flags") or [arg["name"]]
    return ", ".join(f"`{flag}`" for flag in flags)


def compute_describe_fingerprint(payload: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 over normalized `--describe` JSON."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def extract_marked_block(text: str, marker: str, *, source: str = "<input>") -> str:
    """Extract content between unique `BEGIN:<marker>` and `END:<marker>` markers."""
    begin_re = re.compile(_BEGIN_RE_TMPL.format(name=re.escape(marker)))
    end_re = re.compile(_END_RE_TMPL.format(name=re.escape(marker)))
    begins = list(begin_re.finditer(text))
    ends = list(end_re.finditer(text))
    if len(begins) == 0:
        raise ValueError(f"{source}: missing BEGIN:{marker} marker")
    if len(begins) > 1:
        raise ValueError(f"{source}: duplicate BEGIN:{marker} marker ({len(begins)} found)")
    if len(ends) == 0:
        raise ValueError(f"{source}: missing END:{marker} marker")
    if len(ends) > 1:
        raise ValueError(f"{source}: duplicate END:{marker} marker ({len(ends)} found)")
    start = begins[0].end()
    end = ends[0].start()
    if start >= end:
        raise ValueError(f"{source}: END:{marker} appears before BEGIN:{marker}")
    return text[start:end].strip("\n")


def inject_marked_block(text: str, marker: str, content: str, *, target: str = "<target>") -> str:
    """Replace content between unique `BEGIN:<marker>` and `END:<marker>` markers."""
    begin_re = re.compile(_BEGIN_RE_TMPL.format(name=re.escape(marker)))
    end_re = re.compile(_END_RE_TMPL.format(name=re.escape(marker)))
    begins = list(begin_re.finditer(text))
    ends = list(end_re.finditer(text))
    if len(begins) == 0:
        raise ValueError(f"{target}: missing BEGIN:{marker} marker")
    if len(begins) > 1:
        raise ValueError(f"{target}: duplicate BEGIN:{marker} marker ({len(begins)} found)")
    if len(ends) == 0:
        raise ValueError(f"{target}: missing END:{marker} marker")
    if len(ends) > 1:
        raise ValueError(f"{target}: duplicate END:{marker} marker ({len(ends)} found)")
    start = begins[0].end()
    end = ends[0].start()
    if start > end:
        raise ValueError(f"{target}: END:{marker} appears before BEGIN:{marker}")
    clean = content.strip("\n")
    return f"{text[:start]}\n{clean}\n{text[end:]}"


def _rewrite_links_for_skill(text: str, source_rel: str) -> str:
    """Rewrite relative Markdown links from `docs/*.md` for standalone `skills/phone-lab/references/*.md`."""
    source_dir = PurePosixPath(source_rel).parent

    def _replace(match: re.Match[str]) -> str:
        label, target = match.group(1), match.group(2)
        if target.startswith(("http://", "https://", "mailto:", "#")):
            return match.group(0)
        path_part, sep, anchor = target.partition("#")
        base_name = PurePosixPath(path_part).name
        if base_name in _DOC_TO_REF_MAP:
            rewritten = _DOC_TO_REF_MAP[base_name]
            if sep:
                return f"[{label}]({rewritten}#{anchor})"
            return f"[{label}]({rewritten})"
        # External repo file outside the 5-file skill payload: render as inline code
        joined = (source_dir / path_part).as_posix()
        norm_parts: list[str] = []
        for part in joined.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                if norm_parts:
                    norm_parts.pop()
                continue
            norm_parts.append(part)
        repo_rel = "/".join(norm_parts)
        return f"`{repo_rel}`"

    return _MD_LINK_RE.sub(_replace, text)


def _harden_cli_prefix(text: str) -> str:
    """Ensure generated skill snippets use safe-path Python (`python3 -P -m phonelab`)."""
    return text.replace("python3 -m phonelab", "python3 -P -m phonelab")


def _normalize_lf(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.endswith("\n"):
        normalized += "\n"
    return normalized


def validate_production_constants(
    *,
    safety_block: str,
    workflows_ref: str,
    sessions_ref: str,
    evidence_ref: str,
) -> list[str]:
    """Validate that generated skill docs stay aligned with `phonelab/handoff.py` and `phonelab/evidence.py`."""
    errors: list[str] = []
    for code in VALID_HANDOFF_CODES:
        if code not in safety_block:
            errors.append(f"safety contract missing handoff code {code}")
        if code not in sessions_ref:
            errors.append(f"references/sessions-handoffs.md missing handoff code {code}")
        if code not in workflows_ref:
            errors.append(f"references/workflows.md missing handoff code {code}")
    for claim in VALID_CLAIMS:
        if claim not in evidence_ref:
            errors.append(f"references/evidence-benchmarks.md missing evidence claim {claim!r}")
    for verdict in VALID_VERDICTS:
        if verdict not in evidence_ref:
            errors.append(f"references/evidence-benchmarks.md missing evidence verdict {verdict!r}")
    for tier in VALID_EVIDENCE_TIERS:
        if tier not in evidence_ref:
            errors.append(f"references/evidence-benchmarks.md missing evidence tier {tier!r}")
    return errors


def render_agent_guide(payload: dict[str, Any]) -> str:
    """Render deterministic Markdown agent guidance from a `--describe` payload."""
    fingerprint = compute_describe_fingerprint(payload)
    lines: list[str] = [
        "# phone-lab Agent Guide",
        "",
        "<!-- Generated by tools/gen_agent_guide.py from phonelab/registry.py (--describe). Do not edit by hand. -->",
        "",
        "This reference is generated directly from [`phonelab/registry.py`](../phonelab/registry.py)",
        f"(schema `{payload['schema']}`, result envelope `{payload['result_schema']}`, invocation metrics `{payload['invocation_schema']}`).",
        "Regenerate with `python3 tools/gen_agent_guide.py --write` and check parity with `python3 tools/gen_agent_guide.py --check`.",
        "",
        f"Catalog summary: **{payload['command_count']}** commands (**{payload['typed_count']}** typed, **{payload['compat_count']}** compat).",
        f"Describe fingerprint (SHA-256): `{fingerprint}`.",
        "",
        "## Safety Boundaries",
        "",
        "- **No general ADB passthrough:** Use typed `phonelab` commands rather than unscoped raw `adb`.",
        "- **No PATH interception:** `phone-lab` does not shadow or intercept system `adb` binaries.",
        "- **No unrestricted settings or package management:** Covered device mutations require an active lease and open session journal; destructive and provisioning actions are `lab`-role only.",
        "- **No arbitrary shell wrappers:** `lock run -- <cmd>` and `exec -- <cmd>` are restricted to explicitly configured `role: \"lab\"` devices; unlisted devices fail closed to `role: \"personal\"`.",
        "- **Explicit device selection:** Pass `--device <alias>`, `--model <model>`, or `--serial <serial>` when multiple devices are attached. Never log or commit real serials.",
        "- **Check raw ADB hygiene:** Run `python3 tools/lint_raw_adb.py` (warning-only by default; `--strict` fails on unexempted invocations).",
        "",
        "## Global Flags (Order-Independent Before `--`)",
        "",
        "| Flag(s) | Kind | Description |",
        "| --- | --- | --- |",
    ]

    for gf in payload["global_flags"]:
        flags = ", ".join(f"`{f}`" for f in gf["flags"])
        lines.append(f"| {flags} | `{gf['kind']}` | {_escape_cell(gf['description'])} |")

    lines.extend(
        [
            "",
            "## Exit Codes",
            "",
            "| Code | Meaning |",
            "| --- | --- |",
        ]
    )
    for code, desc in sorted(payload["exit_codes"].items(), key=lambda item: int(item[0])):
        lines.append(f"| `{code}` | {_escape_cell(desc)} |")

    lines.extend(
        [
            "",
            f"Reserved owner handoff exit code: `{payload['reserved_exit_codes']['owner_handoff']}`.",
            "",
            "## Command Catalog",
            "",
            "| Command | Mode | Evidence Class | Device | Mutating | Lock | Exit Codes | Summary |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )

    for cmd in payload["commands"]:
        dev = "yes" if cmd["requires_device"] else "no"
        mut = "yes" if cmd["mutating"] else "no"
        lck = "yes" if cmd["uses_lock"] else "no"
        exits = ", ".join(f"`{c}`" for c in sorted(cmd["exit_codes"], key=int))
        suffix = " (accepts `--`)" if cmd.get("passthrough_delimiter") else ""
        lines.append(
            f"| `{cmd['command']}` | `{cmd['mode']}` | `{cmd['evidence_class']}` | "
            f"{dev} | {mut} | {lck} | {exits} | {_escape_cell(cmd['summary'])}{suffix} |"
        )

    lines.extend(
        [
            "",
            "## Typed Command Reference",
            "",
            "Commands with `mode: typed` are verified 1:1 against the live parser (`verify_typed_spec_parity`).",
            "",
        ]
    )

    for cmd in payload["commands"]:
        if cmd["mode"] != "typed":
            continue
        lines.append(f"### `{cmd['command']}`")
        lines.append("")
        lines.append(f"{cmd['summary']}.")
        lines.append("")
        args = cmd.get("args") or []
        if not args:
            lines.append("_No command-specific arguments._")
            lines.append("")
            continue
        lines.append("| Argument | Kind | Required | Default | Choices | Help |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for arg in args:
            req = "yes" if arg.get("required") else "no"
            choices = ", ".join(f"`{c}`" for c in arg.get("choices") or ()) or "—"
            help_text = _escape_cell(arg.get("help") or "") or "—"
            lines.append(
                f"| {_format_arg_name(arg)} | `{arg['kind']}` | {req} | "
                f"{_format_default(arg)} | {choices} | {help_text} |"
            )
        lines.append("")

    lines.extend(
        [
            "## Related Docs",
            "",
            "- [`workflow-recipes.md`](workflow-recipes.md) — copy-paste workflows for locking, captures, UI driving, evidence, and recovery",
            "- [`session-journals.md`](session-journals.md) — durable session journals, personal-role recovery, and exit-20 handoffs",
            "- [`benchmark-recipe.md`](benchmark-recipe.md) — ABBA/BAAB thermal-gated benchmarks and session receipts",
            "- [`skill-install.md`](skill-install.md) — standalone skill installation and trusted runtime provisioning",
            "- [`provisioning.md`](provisioning.md) — pool roles, guarded fastboot, and lab-only boundaries",
            "- [`extension-boundary.md`](extension-boundary.md) — schema-only extension boundary for external parsers",
            "",
        ]
    )
    return _normalize_lf("\n".join(lines))


def _code_list(names: Sequence[str]) -> str:
    return ", ".join(f"`{name}`" for name in names) or "—"


def render_negative_triggers(recipes: Mapping[str, Any]) -> list[str]:
    """Render the `Do Not Bypass` bullets for SKILL.md from `docs/recipes/recipes.json`."""
    lines = []
    for trig in recipes["negative_triggers"]:
        use = " or ".join(u if u.startswith("a ") else f"`{u}`" for u in trig["use"])
        lines.append(f"- Not {', '.join(trig['instead_of'])}: use {use}. {trig['reason']}")
    return lines


def render_recipe_tables(recipes: Mapping[str, Any]) -> list[str]:
    """Render the operation matrix and disposition tables for `references/workflows.md`."""
    lines = [
        "## 10. Covered Operations and Roles",
        "",
        "From `docs/recipes/recipes.json`, which also holds examples and per-exit-code failure policies.",
        "`lab` commands are never for `personal` devices. For those marked †, the CLI does not check the",
        "role itself, so you must.",
        "",
        "| Operation | `personal` and `lab` | `lab` only | Required artifacts |",
        "| --- | --- | --- | --- |",
    ]
    for op in recipes["operations"]:
        shared = [f"`{c['command']}`" for c in op["commands"] if "personal" in c["roles"]]
        lab = [
            f"`{c['command']}`" + ("†" if c["role_enforcement"] == "recipe" else "")
            for c in op["commands"]
            if "personal" not in c["roles"]
        ]
        if not op["commands"]:
            shared = ["Python library only"]
        artifacts = ", ".join(a["name"] for a in op["required_artifacts"])
        lines.append(f"| `{op['id']}` | {', '.join(shared) or '—'} | {', '.join(lab) or '—'} | {artifacts} |")
    lines += [
        "",
        "## 11. Existing Helper Scripts",
        "",
        "Every disposition is provisional: do not retire a helper until a replay shows the same behavior.",
        "",
        *(f"- `{name}`: {meaning}" for name, meaning in recipes["dispositions"].items()),
        "",
        "| Cluster | Helper operation | Disposition | Related operations |",
        "| --- | --- | --- | --- |",
    ]
    for cluster in recipes["clusters"]:
        for item in cluster["items"]:
            lines.append(
                f"| {cluster['title']} | {item['operation_class']} | `{item['disposition']}` | "
                f"{_code_list(item['related_operations'])} |"
            )
    return lines


def render_skill_md(safety_block: str, recipes: Mapping[str, Any]) -> str:
    """Render `skills/phone-lab/SKILL.md` with strict 2-field quoted YAML frontmatter."""
    quoted_desc = json.dumps(SKILL_DESCRIPTION, ensure_ascii=True)
    lines = [
        "---",
        f"name: {SKILL_NAME}",
        f"description: {quoted_desc}",
        "---",
        "",
        "# phone-lab",
        "",
        "<!-- Generated by tools/gen_agent_guide.py. Do not edit by hand. -->",
        "",
        "## Trusted Runtime Preflight",
        "",
        "- Establish trust before module discovery. Never run plain `python3 -m phonelab` from an untrusted cwd (cwd precedes `PYTHONPATH`).",
        "- Prefer an installed absolute interpreter with safe-path isolation: `python3 -P -m phonelab --describe` (or `PYTHONSAFEPATH=1` on Python 3.11+; `-I` also works when user-site packages are not needed). Keep one runtime per session.",
        "- Checkout fallback (preserving caller cwd): `PYTHONPATH=\"$PHONE_LAB_ROOT\" \"$TRUSTED_PYTHON\" -P -m phonelab ...` (no `cd` needed; `-P` blocks any cwd decoy while honoring `PYTHONPATH`).",
        "- Check `--describe` only when verifying capability compatibility; live syntax never overrides safety.",
        "- If missing, incompatible, or failing: stop with setup guidance. Never search repos, install packages, guess flags, or substitute raw `adb`.",
        "",
        "## Safety Contract",
        "",
        f"<!-- BEGIN:{MARKER_GENERATED_SAFETY} -->",
        safety_block.strip("\n"),
        f"<!-- END:{MARKER_GENERATED_SAFETY} -->",
        "",
        "## Do Not Bypass",
        "",
        *render_negative_triggers(recipes),
        "- If no typed command fits, stop and report the gap. Never write a replacement wrapper.",
        "",
        "## Task Routing",
        "",
        "- Routine discovery, leasing, capture, UI driving, trails: [references/workflows.md](references/workflows.md)",
        "- Stale leases, quarantine, `lock reconcile`, journals, exit-`20` handoffs: [references/sessions-handoffs.md](references/sessions-handoffs.md)",
        "- Non-root `check-maps --evidence`, receipts, ABBA/BAAB benchmarks: [references/evidence-benchmarks.md](references/evidence-benchmarks.md)",
        "- Exact command catalog, global flags, exit codes, fingerprint: [references/commands.md](references/commands.md)",
        "",
        "## Core Command Patterns",
        "",
        "```bash",
        "python3 -P -m phonelab --describe",
        "python3 -P -m phonelab devices --pool --json",
        "python3 -P -m phonelab --device <alias> inventory --json",
        "python3 -P -m phonelab lock status --device <alias> --json",
        "python3 -P -m phonelab --device <alias> capture --display active --assert-nonblack --json",
        "python3 -P -m phonelab --device <alias> check-maps com.example.app libdriver.so --evidence --claim library_loaded --json",
        "```",
        "",
        "## Read When",
        "",
        "| Load | When |",
        "| --- | --- |",
        "| [references/workflows.md](references/workflows.md) | Device selection, `lock run`, `--session`, capture, UI driving, recovery |",
        "| [references/sessions-handoffs.md](references/sessions-handoffs.md) | Journal restoration, owner edits, personal role, `WAIT_*` handoffs |",
        "| [references/evidence-benchmarks.md](references/evidence-benchmarks.md) | `check-maps --evidence`, `claim`/`verdict`/`evidence_tier`, receipts, ABBA/BAAB |",
        "| [references/commands.md](references/commands.md) | Full command catalog, flags, exit codes, `--describe` SHA-256 |",
    ]
    return _normalize_lf("\n".join(lines))


def render_commands_reference(payload: dict[str, Any]) -> str:
    """Render compact `skills/phone-lab/references/commands.md` with normalized SHA-256 fingerprint."""
    fingerprint = compute_describe_fingerprint(payload)
    lines: list[str] = [
        "# phone-lab Command Reference",
        "",
        "<!-- Generated by tools/gen_agent_guide.py from phonelab/registry.py (--describe). Do not edit by hand. -->",
        "",
        f"Schema: `{payload['schema']}` | Result: `{payload['result_schema']}` | Metrics: `{payload['invocation_schema']}`.",
        f"Commands: **{payload['command_count']}** (**{payload['typed_count']}** typed, **{payload['compat_count']}** compat).",
        f"Describe fingerprint (SHA-256): `{fingerprint}`.",
        "",
        "Always invoke with a trusted safe-path runtime (see [../SKILL.md](../SKILL.md)).",
        "",
        "## Global Flags (Order-Independent Before `--`)",
        "",
        "| Flag(s) | Kind | Description |",
        "| --- | --- | --- |",
    ]
    for gf in payload["global_flags"]:
        flags = ", ".join(f"`{f}`" for f in gf["flags"])
        lines.append(f"| {flags} | `{gf['kind']}` | {_escape_cell(gf['description'])} |")

    lines.extend(
        [
            "",
            "## Exit Codes",
            "",
            "| Code | Meaning |",
            "| --- | --- |",
        ]
    )
    for code, desc in sorted(payload["exit_codes"].items(), key=lambda item: int(item[0])):
        lines.append(f"| `{code}` | {_escape_cell(desc)} |")

    lines.extend(
        [
            "",
            "## Command Catalog",
            "",
            "| Command | Mode | Class | Dev | Mut | Lock | Exits | Summary |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for cmd in payload["commands"]:
        dev = "y" if cmd["requires_device"] else "n"
        mut = "y" if cmd["mutating"] else "n"
        lck = "y" if cmd["uses_lock"] else "n"
        exits = ",".join(sorted(cmd["exit_codes"], key=int))
        suffix = " (`--`)" if cmd.get("passthrough_delimiter") else ""
        lines.append(
            f"| `{cmd['command']}` | `{cmd['mode']}` | `{cmd['evidence_class']}` | "
            f"{dev} | {mut} | {lck} | `{exits}` | {_escape_cell(cmd['summary'])}{suffix} |"
        )

    lines.extend(
        [
            "",
            "## Typed Command Key Flags",
            "",
        ]
    )
    for cmd in payload["commands"]:
        if cmd["mode"] != "typed":
            continue
        args = cmd.get("args") or []
        if not args:
            lines.append(f"- `{cmd['command']}`: _(no command-specific arguments)_")
            continue
        parts = []
        for arg in args:
            label = f"<{arg['dest']}>" if arg.get("positional") else "/".join(arg.get("flags") or [arg["name"]])
            if arg.get("required"):
                label += " *"
            choices = arg.get("choices") or ()
            if choices:
                label += f" ({'|'.join(str(c) for c in choices)})"
            parts.append(f"`{label}`")
        lines.append(f"- `{cmd['command']}`: {', '.join(parts)}")

    lines.extend(
        [
            "",
            "## Related References",
            "",
            "- [workflows.md](workflows.md)",
            "- [sessions-handoffs.md](sessions-handoffs.md)",
            "- [evidence-benchmarks.md](evidence-benchmarks.md)",
        ]
    )
    return _normalize_lf("\n".join(lines))


def render_workflows_reference(workflow_doc_text: str, recipes: Mapping[str, Any]) -> str:
    """Render `skills/phone-lab/references/workflows.md` from `docs/workflow-recipes.md` and the recipes."""
    excerpt = extract_marked_block(
        workflow_doc_text, MARKER_WORKFLOWS, source="docs/workflow-recipes.md"
    )
    rewritten = _harden_cli_prefix(_rewrite_links_for_skill(excerpt, "docs/workflow-recipes.md"))
    lines = [
        "# phone-lab Workflows",
        "",
        "<!-- Generated by tools/gen_agent_guide.py from docs/workflow-recipes.md and docs/recipes/recipes.json. Do not edit by hand. -->",
        "",
        "All examples assume a trusted safe-path runtime (see [../SKILL.md](../SKILL.md)).",
        "See [commands.md](commands.md) for the full catalog and [sessions-handoffs.md](sessions-handoffs.md) for recovery details.",
        "",
        rewritten,
        "",
        *render_recipe_tables(recipes),
    ]
    return _normalize_lf("\n".join(lines))


def render_sessions_reference(sessions_doc_text: str) -> str:
    """Render standalone `skills/phone-lab/references/sessions-handoffs.md` from `docs/session-journals.md`."""
    excerpt = extract_marked_block(
        sessions_doc_text, MARKER_SESSIONS, source="docs/session-journals.md"
    )
    rewritten = _harden_cli_prefix(_rewrite_links_for_skill(excerpt, "docs/session-journals.md"))
    handoff_list = ", ".join(f"`{code}`" for code in VALID_HANDOFF_CODES)
    lines = [
        "# phone-lab Sessions, Recovery, and Owner Handoffs",
        "",
        "<!-- Generated by tools/gen_agent_guide.py from docs/session-journals.md. Do not edit by hand. -->",
        "",
        f"Canonical exit-`{OWNER_HANDOFF_EXIT_CODE}` handoff codes (from `phonelab/handoff.py`): {handoff_list}.",
        "",
        rewritten,
        "",
        "## Related References",
        "",
        "- [../SKILL.md](../SKILL.md)",
        "- [workflows.md](workflows.md)",
        "- [commands.md](commands.md)",
    ]
    return _normalize_lf("\n".join(lines))


def render_evidence_reference(bench_doc_text: str) -> str:
    """Render standalone `skills/phone-lab/references/evidence-benchmarks.md` from `docs/benchmark-recipe.md`."""
    excerpt = extract_marked_block(
        bench_doc_text, MARKER_EVIDENCE, source="docs/benchmark-recipe.md"
    )
    rewritten = _harden_cli_prefix(_rewrite_links_for_skill(excerpt, "docs/benchmark-recipe.md"))
    claims_list = ", ".join(f"`{c}`" for c in VALID_CLAIMS)
    verdicts_list = ", ".join(f"`{v}`" for v in VALID_VERDICTS)
    tiers_list = ", ".join(f"`{t}`" for t in VALID_EVIDENCE_TIERS)
    lines = [
        "# phone-lab Evidence, Receipts, and Benchmarks",
        "",
        "<!-- Generated by tools/gen_agent_guide.py from docs/benchmark-recipe.md. Do not edit by hand. -->",
        "",
        "## Non-Root Evidence Model",
        "",
        "Source: `phonelab/evidence.py`. Keep `claim`, `verdict`, and `evidence_tier` strictly separate.",
        "",
        f"- **Claims:** {claims_list}",
        f"- **Verdicts:** {verdicts_list}",
        f"- **Evidence tiers:** {tiers_list}",
        "- Never upgrade `unavailable` or inconclusive non-root observations to `verified`.",
        "- Process mappings (`process_mapping`) prove `library_loaded` only, never `active_renderer`.",
        "",
        rewritten,
        "",
        "## Related References",
        "",
        "- [../SKILL.md](../SKILL.md)",
        "- [workflows.md](workflows.md)",
        "- [sessions-handoffs.md](sessions-handoffs.md)",
    ]
    return _normalize_lf("\n".join(lines))


def generate_text() -> tuple[str, list[str]]:
    """Generate `docs/agent-guide.md` text only (legacy single-file interface)."""
    parser = build_parser(raise_on_error=True)
    parity_errors = verify_typed_spec_parity(parser)
    if parity_errors:
        return "", parity_errors
    payload = build_describe_payload(parser)
    return render_agent_guide(payload), []


def render_all_targets(repo_root: Path = REPO_ROOT) -> tuple[dict[str, str], list[str]]:
    """Render all managed outputs purely in memory from `repo_root` and live registry."""
    errors: list[str] = []
    parser = build_parser(raise_on_error=True)
    parity_errors = verify_typed_spec_parity(parser)
    if parity_errors:
        return {}, [f"registry parity error: {err}" for err in parity_errors]
    payload = build_describe_payload(parser)

    wf_path = repo_root / "docs" / "workflow-recipes.md"
    sj_path = repo_root / "docs" / "session-journals.md"
    br_path = repo_root / "docs" / "benchmark-recipe.md"
    agents_path = repo_root / "AGENTS.md"

    for p in (wf_path, sj_path, br_path, agents_path):
        if not p.is_file():
            errors.append(f"missing source input: {p.relative_to(repo_root).as_posix()}")
    if errors:
        return {}, errors

    recipes, recipe_errors = load_recipes(repo_root)
    if recipe_errors:
        return {}, recipe_errors

    try:
        wf_text = wf_path.read_text(encoding="utf-8")
        sj_text = sj_path.read_text(encoding="utf-8")
        br_text = br_path.read_text(encoding="utf-8")
        agents_text = agents_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return {}, [f"non-UTF-8 source input: {exc}"]

    try:
        safety_block = extract_marked_block(
            wf_text, MARKER_SAFETY_CONTRACT, source="docs/workflow-recipes.md"
        )
        agents_updated = _normalize_lf(
            inject_marked_block(
                agents_text, MARKER_GENERATED_SAFETY, safety_block, target="AGENTS.md"
            )
        )
        workflows_ref = render_workflows_reference(wf_text, recipes)
        sessions_ref = render_sessions_reference(sj_text)
        evidence_ref = render_evidence_reference(br_text)
    except ValueError as exc:
        return {}, [str(exc)]

    const_errors = validate_production_constants(
        safety_block=safety_block,
        workflows_ref=workflows_ref,
        sessions_ref=sessions_ref,
        evidence_ref=evidence_ref,
    )
    if const_errors:
        return {}, const_errors

    outputs = {
        "docs/agent-guide.md": render_agent_guide(payload),
        "AGENTS.md": agents_updated,
        "skills/phone-lab/SKILL.md": render_skill_md(safety_block, recipes),
        "skills/phone-lab/references/commands.md": render_commands_reference(payload),
        "skills/phone-lab/references/workflows.md": workflows_ref,
        "skills/phone-lab/references/sessions-handoffs.md": sessions_ref,
        "skills/phone-lab/references/evidence-benchmarks.md": evidence_ref,
    }
    return outputs, []


def _diff_text(path_label: str, actual: str, expected: str) -> str:
    return "".join(
        difflib.unified_diff(
            actual.splitlines(keepends=True),
            expected.splitlines(keepends=True),
            fromfile=path_label,
            tofile=f"<generated:{path_label}>",
            n=2,
        )
    )


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Generate or verify docs/agent-guide.md, AGENTS.md safety block, and skills/phone-lab/."
    )
    ap.add_argument(
        "--output",
        default=None,
        help="legacy single-file target markdown path for agent-guide only",
    )
    ap.add_argument(
        "--root",
        default=str(REPO_ROOT),
        help="repository root for multi-target generation/check (default: repo root)",
    )
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="verify outputs match generated content without writing",
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="write all managed generated outputs",
    )
    args = ap.parse_args(list(argv) if argv is not None else None)

    # Legacy single-file agent-guide mode when --output is explicitly provided
    if args.output is not None:
        expected, parity_errors = generate_text()
        if parity_errors:
            for err in parity_errors:
                print(f"registry parity error: {err}", file=sys.stderr)
            return 1
        out_path = Path(args.output)
        if args.check:
            if not out_path.is_file():
                print(f"agent-guide check FAILED: missing {out_path}", file=sys.stderr)
                return 1
            actual = out_path.read_text(encoding="utf-8")
            if actual != expected:
                print("agent-guide check FAILED: docs drift from phonelab/registry.py", file=sys.stderr)
                print(_diff_text(str(out_path), actual, expected), file=sys.stderr)
                print("Re-run: python3 tools/gen_agent_guide.py --write", file=sys.stderr)
                return 1
            print("agent-guide check ok (0 drift)")
            return 0
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(expected, encoding="utf-8", newline="\n")
        print(f"wrote {out_path} ({len(expected.splitlines())} lines)")
        return 0

    root = Path(args.root).resolve()
    outputs, errors = render_all_targets(root)
    if errors:
        for err in errors:
            print(f"generator error: {err}", file=sys.stderr)
        return 1

    if args.check:
        drifted: list[str] = []
        for rel, expected in outputs.items():
            full = root / rel
            if not full.is_file():
                print(f"agent-guide check FAILED: missing {rel}", file=sys.stderr)
                drifted.append(rel)
                continue
            try:
                actual = full.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                print(f"agent-guide check FAILED: non-UTF-8 {rel}", file=sys.stderr)
                drifted.append(rel)
                continue
            if actual != expected:
                print(f"agent-guide check FAILED: drift in {rel}", file=sys.stderr)
                diff = _diff_text(rel, actual, expected)
                if diff:
                    print(diff, file=sys.stderr)
                drifted.append(rel)
        if drifted:
            print("Re-run: python3 tools/gen_agent_guide.py --write", file=sys.stderr)
            return 1
        print(f"agent-guide check ok (0 drift across {len(outputs)} managed file(s))")
        return 0

    for rel, content in outputs.items():
        full = root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8", newline="\n")
        print(f"wrote {rel} ({len(content.splitlines())} lines, {len(content.encode('utf-8'))} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
