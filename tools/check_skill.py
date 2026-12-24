#!/usr/bin/env python3
"""Non-mutating stdlib-only validator for the canonical `skills/phone-lab/` skill payload.

Imports the shared generator (`tools/gen_agent_guide.py`) for in-memory comparison and
never writes or modifies any file on disk.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import stat
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from phonelab.__main__ import build_parser  # noqa: E402
from phonelab.evidence import (  # noqa: E402
    VALID_CLAIMS,
    VALID_EVIDENCE_TIERS,
    VALID_VERDICTS,
)
from phonelab.handoff import VALID_HANDOFF_CODES  # noqa: E402
from phonelab.registry import (  # noqa: E402
    CliParseError,
    build_describe_payload,
    parse_cli,
    verify_typed_spec_parity,
)
from tools import check_cleanroom, gen_agent_guide  # noqa: E402

SKILL_ROOT_REL = "skills/phone-lab"
SKILL_MD_REL = "skills/phone-lab/SKILL.md"
REFERENCE_FILES: tuple[str, ...] = (
    "skills/phone-lab/references/commands.md",
    "skills/phone-lab/references/workflows.md",
    "skills/phone-lab/references/sessions-handoffs.md",
    "skills/phone-lab/references/evidence-benchmarks.md",
)
EXPECTED_SKILL_FILES: frozenset[str] = frozenset({SKILL_MD_REL, *REFERENCE_FILES})

SKILL_MD_MAX_LINES = 119
SKILL_MD_MAX_BYTES = 6144
REF_MAX_LINES = 300
REF_MAX_BYTES = 16 * 1024
TOTAL_PAYLOAD_MAX_BYTES = 64 * 1024
SKILL_MD_MAX_COMMAND_PATTERNS = 6
DESCRIPTION_MAX_CHARS = 1023

GENERATOR_INPUT_FILES: tuple[str, ...] = (
    "docs/workflow-recipes.md",
    "docs/session-journals.md",
    "docs/benchmark-recipe.md",
    "docs/skill-install.md",
    "docs/recipes/recipes.json",
    "AGENTS.md",
)
DOC_LINK_CHECK_FILES: tuple[str, ...] = (
    "README.md",
    "docs/feature-map.md",
    "docs/skill-install.md",
    "docs/workflow-recipes.md",
)

_RETIRED_LINK_MARKERS: tuple[str, ...] = (
    "skills/adaptive",
    "skills/phone-lab-verify",
    "skills/phone-lab-journey",
    "phone-lab-verify/scripts/verify.py",
    "phone-lab-journey/scripts/journey_to_script.py",
    "phone-lab-journey/scripts/journey_results.py",
    "verify.py",
    "journey_to_script.py",
    "journey_results.py",
)

_ALLOWED_GITHUB_REPOS = frozenset(
    {
        "saariuslystoned/phone-lab",
        "trycua/cua",
    }
)
_PRIVATE_REF_RE = re.compile(
    r"(?:~/Developer\b|https?://github\.com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+))",
    re.I,
)

_SHELL_LANGS = frozenset({"bash", "sh", "shell", "zsh", "console"})
_READONLY_ADB_VERBS = frozenset({"devices", "version", "help", "start-server"})
_MUTATING_OR_UNSCOPED_ADB_RE = re.compile(
    r"^(?:-[sP]|-H|-L|-t)$"
)
_SHELL_WRAPPER_NAMES = frozenset({"sh", "bash", "zsh", "dash", "ksh"})

_PLACEHOLDER_MAP: dict[str, str] = {
    "<alias>": "lab-alpha",
    "<dev>": "lab-alpha",
    "<device>": "lab-alpha",
    "<owner>": "test-owner",
    "<ref>": "e7f67h",
    "<serial>": "FAKE-SERIAL-001",
    "<model>": "Test Device",
    "<workload-cmd>": "true",
    "<workload-command>": "true",
    "<slot-vitals.jsonl>": "vitals.jsonl",
    "<cmd>": "true",
    "<package>": "com.example.app",
    "<hex>": "0" * 64,
}
_GENERIC_PLACEHOLDER_RE = re.compile(r"<[A-Za-z0-9_.,:/ -]+>")
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")
_MD_REF_DEF_RE = re.compile(r"^\s*\[[^\]]+\]:\s*(\S+)", re.M)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.M)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


@dataclass(frozen=True)
class SkillViolation:
    rule: str
    path: str
    detail: str
    line: int = 0

    def format(self) -> str:
        loc = f"{self.path}:{self.line}" if self.line > 0 else self.path
        return f"{loc}: [{self.rule}] {self.detail}"

    def to_dict(self) -> dict[str, Any]:
        return {"rule": self.rule, "path": self.path, "line": self.line, "detail": self.detail}


def _slugify_heading(text: str) -> str:
    clean = re.sub(r"`([^`]*)`", r"\1", text)
    clean = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", clean)
    clean = clean.strip().lower()
    clean = re.sub(r"[^\w\s-]", "", clean)
    clean = re.sub(r"\s+", "-", clean)
    clean = re.sub(r"-+", "-", clean).strip("-")
    return clean


def _strip_fenced_blocks(text: str) -> str:
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        m = re.match(r"^\s*(`{3,}|~{3,})", line)
        if m:
            tok = m.group(1)
            if not in_fence:
                in_fence = True
                fence_char = tok[0]
                fence_len = len(tok)
                out.append("")
                continue
            if tok[0] == fence_char and len(tok) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
                out.append("")
                continue
        out.append("" if in_fence else line)
    return "\n".join(out)


def _strip_inline_code(line: str) -> str:
    return re.sub(r"`[^`]*`", "", line)


def _collect_headings(text: str) -> set[str]:
    stripped = _strip_fenced_blocks(text)
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for m in _HEADING_RE.finditer(stripped):
        slug = _slugify_heading(m.group(2))
        if not slug:
            continue
        if slug not in counts:
            counts[slug] = 0
            anchors.add(slug)
        else:
            counts[slug] += 1
            anchors.add(f"{slug}-{counts[slug]}")
    return anchors


def _extract_shell_blocks(text: str) -> list[tuple[int, str]]:
    """Return list of (start_lineno, code) for fenced shell code blocks."""
    blocks: list[tuple[int, str]] = []
    lines = text.splitlines()
    in_fence = False
    is_shell = False
    start_line = 0
    buf: list[str] = []
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(lines, 1):
        m = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if m:
            tok, info = m.group(1), m.group(2).strip().lower()
            if not in_fence:
                in_fence = True
                fence_char = tok[0]
                fence_len = len(tok)
                lang = info.split()[0] if info else ""
                is_shell = lang in _SHELL_LANGS
                start_line = idx + 1
                buf = []
                continue
            if tok[0] == fence_char and len(tok) >= fence_len:
                if is_shell:
                    blocks.append((start_line, "\n".join(buf)))
                in_fence = False
                is_shell = False
                buf = []
                continue
        if in_fence and is_shell:
            buf.append(line)
    return blocks


def _join_continuations(code: str) -> list[tuple[int, str]]:
    logical: list[tuple[int, str]] = []
    buf = ""
    start_offset = 0
    for offset, raw in enumerate(code.splitlines()):
        stripped = raw.rstrip()
        if not buf:
            start_offset = offset
        if stripped.endswith("\\") and not stripped.endswith("\\\\"):
            buf += stripped[:-1].rstrip() + " "
            continue
        buf += stripped
        logical.append((start_offset, buf.strip()))
        buf = ""
    if buf.strip():
        logical.append((start_offset, buf.strip()))
    return logical


def _split_shell_segments(tokens: list[str]) -> list[list[str]]:
    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok in ("&&", "||", ";", "|"):
            if cur:
                segments.append(cur)
                cur = []
            continue
        cur.append(tok)
    if cur:
        segments.append(cur)
    return segments


def _substitute_placeholders(token: str) -> str:
    if token in _PLACEHOLDER_MAP:
        return _PLACEHOLDER_MAP[token]
    out = token
    for key, val in _PLACEHOLDER_MAP.items():
        out = out.replace(key, val)
    return _GENERIC_PLACEHOLDER_RE.sub("placeholder", out)


def _extract_adb_verb(tokens: list[str]) -> str | None:
    if not tokens:
        return None
    exe = PurePosixPath(tokens[0]).name
    if exe not in ("adb", "adb.exe"):
        return None
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if _MUTATING_OR_UNSCOPED_ADB_RE.match(tok):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok
    return None


def _strip_phonelab_prefix(tokens: list[str]) -> list[str] | None:
    """If `tokens` invokes phonelab, return argv after the module/script name."""
    if not tokens:
        return None
    # Strip leading VAR=VAL env assignments
    idx = 0
    while idx < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return None
    cur = tokens[idx:]
    exe = PurePosixPath(cur[0].strip('"')).name
    if exe == "phonelab":
        return cur[1:]
    if exe.startswith("python") or cur[0] in ("$TRUSTED_PYTHON", "${TRUSTED_PYTHON}"):
        j = 1
        while j < len(cur):
            tok = cur[j]
            if tok in ("-P", "-I", "-E", "-s", "-S", "-u", "-B"):
                j += 1
                continue
            if tok == "-m" and j + 1 < len(cur) and cur[j + 1] == "phonelab":
                return cur[j + 2 :]
            break
    return None


def _validate_shell_tokens(
    rel_path: str,
    lineno: int,
    tokens: list[str],
    parser: argparse.ArgumentParser,
    *,
    context: str = "example",
    depth: int = 0,
) -> list[SkillViolation]:
    if depth > 4 or not tokens:
        return []
    violations: list[SkillViolation] = []

    # Strip leading env assignments
    idx = 0
    while idx < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx]):
        idx += 1
    work = tokens[idx:]
    if not work:
        return []

    exe = PurePosixPath(work[0]).name

    # Unwrap env / exec / command / nohup prefixes
    if exe in ("env", "exec", "command", "nohup"):
        j = 1
        while j < len(work) and (work[j].startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", work[j])):
            j += 1
        if j < len(work):
            return _validate_shell_tokens(rel_path, lineno, work[j:], parser, context=context, depth=depth + 1)
        return []

    # Shell wrappers: sh -c "...", bash -c "...", etc.
    if exe in _SHELL_WRAPPER_NAMES:
        for i, tok in enumerate(work[1:], 1):
            if tok == "-c" and i + 1 < len(work):
                inner = work[i + 1]
                try:
                    lex = shlex.shlex(inner, posix=True, punctuation_chars=";&|()")
                    lex.whitespace_split = True
                    inner_tokens = [t for t in lex if t not in ("(", ")")]
                except ValueError:
                    inner_tokens = inner.split()
                for seg in _split_shell_segments(inner_tokens):
                    violations.extend(
                        _validate_shell_tokens(
                            rel_path,
                            lineno,
                            seg,
                            parser,
                            context=f"{context} shell wrapper ({exe} -c)",
                            depth=depth + 1,
                        )
                    )
                return violations
        return []

    # Direct raw adb invocation check
    adb_verb = _extract_adb_verb(work)
    if adb_verb is not None and adb_verb not in _READONLY_ADB_VERBS:
        violations.append(
            SkillViolation(
                "raw_adb_executable",
                rel_path,
                f"disallowed raw adb '{adb_verb}' in {context}",
                lineno,
            )
        )
        return violations

    # phonelab CLI invocation check
    pl_argv = _strip_phonelab_prefix(work)
    if pl_argv is None:
        return violations

    # Substitute synthetic placeholders for offline parser verification
    sub_argv = [_substitute_placeholders(tok) for tok in pl_argv]

    # Split child command after `--` if present so we can inspect it recursively
    child_argv: list[str] = []
    if "--" in sub_argv:
        delim_idx = sub_argv.index("--")
        child_argv = sub_argv[delim_idx + 1 :]
        # Keep original child tokens for raw-adb check (avoid masking e.g. `adb shell`)
        orig_delim = pl_argv.index("--") if "--" in pl_argv else -1
        orig_child = pl_argv[orig_delim + 1 :] if orig_delim >= 0 else child_argv
    else:
        orig_child = []

    try:
        parse_cli(parser, sub_argv)
    except CliParseError as exc:
        violations.append(
            SkillViolation(
                "cli_invalid_syntax",
                rel_path,
                f"invalid phonelab CLI syntax ({exc}) for argv {sub_argv!r}",
                lineno,
            )
        )
    except SystemExit as exc:
        if exc.code not in (0, None):
            violations.append(
                SkillViolation(
                    "cli_invalid_syntax",
                    rel_path,
                    f"phonelab parser rejected argv {sub_argv!r} (exit {exc.code})",
                    lineno,
                )
            )

    if orig_child:
        for seg in _split_shell_segments(orig_child):
            violations.extend(
                _validate_shell_tokens(
                    rel_path,
                    lineno,
                    seg,
                    parser,
                    context=f"{context} child command after `--`",
                    depth=depth + 1,
                )
            )
    return violations


def validate_shell_command_block(
    rel_path: str,
    code: str,
    parser: argparse.ArgumentParser,
    *,
    start_line: int = 1,
) -> list[SkillViolation]:
    """Validate all shell commands in a fenced block offline (zero device access)."""
    violations: list[SkillViolation] = []
    for offset, line in _join_continuations(code):
        lineno = start_line + offset
        if not line or line.startswith("#"):
            continue
        # Strip unquoted inline comment safely by tokenizing with comment mode
        try:
            lex = shlex.shlex(line, posix=True, punctuation_chars=";&|()")
            lex.whitespace_split = True
            lex.commenters = "#"
            tokens = [t for t in lex if t not in ("(", ")")]
        except ValueError as exc:
            violations.append(
                SkillViolation("cli_invalid_syntax", rel_path, f"unparseable shell line: {exc}", lineno)
            )
            continue
        for seg in _split_shell_segments(tokens):
            violations.extend(_validate_shell_tokens(rel_path, lineno, seg, parser))
    return violations


def parse_strict_frontmatter(rel_path: str, text: str) -> tuple[dict[str, str] | None, list[SkillViolation]]:
    """Strictly parse the 2-field quoted YAML frontmatter required by D8."""
    violations: list[SkillViolation] = []
    if not text.startswith("---\n"):
        return None, [
            SkillViolation("frontmatter_missing", rel_path, "SKILL.md must begin with '---\\n' YAML frontmatter", 1)
        ]
    close_idx = text.find("\n---\n", 4)
    if close_idx == -1:
        return None, [
            SkillViolation("frontmatter_syntax", rel_path, "unterminated YAML frontmatter (expected '\\n---\\n')", 1)
        ]
    block = text[4:close_idx]
    fm_lines = block.split("\n")
    if len(fm_lines) != 2:
        violations.append(
            SkillViolation(
                "frontmatter_syntax",
                rel_path,
                f"frontmatter must contain exactly 2 single-line fields (found {len(fm_lines)} lines)",
                2,
            )
        )
        return None, violations

    parsed: dict[str, str] = {}
    keys_order: list[str] = []
    for offset, raw_line in enumerate(fm_lines, 2):
        if raw_line != raw_line.strip() or "\t" in raw_line or raw_line.startswith("#"):
            violations.append(
                SkillViolation("frontmatter_syntax", rel_path, f"invalid frontmatter line {raw_line!r}", offset)
            )
            continue
        if ":" not in raw_line:
            violations.append(
                SkillViolation("frontmatter_syntax", rel_path, f"missing ':' in frontmatter line {raw_line!r}", offset)
            )
            continue
        key, _, rest = raw_line.partition(":")
        if not re.match(r"^[a-z]+$", key):
            violations.append(
                SkillViolation("frontmatter_syntax", rel_path, f"invalid frontmatter key {key!r}", offset)
            )
            continue
        if not rest.startswith(" "):
            violations.append(
                SkillViolation("frontmatter_syntax", rel_path, f"expected single space after '{key}:'", offset)
            )
            continue
        val_raw = rest[1:]
        if key in parsed:
            violations.append(
                SkillViolation("frontmatter_extra_key", rel_path, f"duplicate frontmatter key {key!r}", offset)
            )
            continue
        keys_order.append(key)
        if key == "name":
            if val_raw != val_raw.strip() or not re.match(r"^[a-z0-9-]+$", val_raw):
                violations.append(
                    SkillViolation("frontmatter_name", rel_path, f"invalid plain name scalar {val_raw!r}", offset)
                )
            parsed["name"] = val_raw
        elif key == "description":
            if not (val_raw.startswith('"') and val_raw.endswith('"') and len(val_raw) >= 2):
                violations.append(
                    SkillViolation(
                        "frontmatter_description_unquoted",
                        rel_path,
                        "description must be a single-line double-quoted YAML string",
                        offset,
                    )
                )
                continue
            try:
                decoded = json.loads(val_raw)
            except ValueError as exc:
                violations.append(
                    SkillViolation("frontmatter_syntax", rel_path, f"invalid quoted description: {exc}", offset)
                )
                continue
            if not isinstance(decoded, str) or "\n" in decoded or "\r" in decoded or "\t" in decoded:
                violations.append(
                    SkillViolation("frontmatter_syntax", rel_path, "description must be single-line text", offset)
                )
                continue
            parsed["description"] = decoded
        else:
            violations.append(
                SkillViolation("frontmatter_extra_key", rel_path, f"disallowed extra frontmatter key {key!r}", offset)
            )

    if keys_order != ["name", "description"] and not violations:
        violations.append(
            SkillViolation(
                "frontmatter_order",
                rel_path,
                f"frontmatter keys must be strictly ['name', 'description'], got {keys_order}",
                2,
            )
        )
    if "name" in parsed and parsed["name"] != gen_agent_guide.SKILL_NAME:
        violations.append(
            SkillViolation(
                "frontmatter_name",
                rel_path,
                f"name must be {gen_agent_guide.SKILL_NAME!r}, got {parsed['name']!r}",
                2,
            )
        )
    if "description" in parsed:
        desc = parsed["description"]
        if len(desc) > DESCRIPTION_MAX_CHARS:
            violations.append(
                SkillViolation(
                    "frontmatter_description_length",
                    rel_path,
                    f"description length {len(desc)} exceeds {DESCRIPTION_MAX_CHARS} chars",
                    3,
                )
            )
        if desc != gen_agent_guide.SKILL_DESCRIPTION:
            violations.append(
                SkillViolation(
                    "frontmatter_description_drift",
                    rel_path,
                    "description does not match canonical SKILL_DESCRIPTION in tools/gen_agent_guide.py",
                    3,
                )
            )
    return parsed if not violations else None, violations


def _check_layout(root: Path) -> tuple[list[SkillViolation], list[str]]:
    violations: list[SkillViolation] = []
    skills_dir = root / "skills"
    if not skills_dir.exists() or not skills_dir.is_dir():
        return [SkillViolation("layout_missing_dir", "skills", "missing skills/ directory")], []
    if skills_dir.is_symlink():
        return [SkillViolation("layout_symlink", "skills", "skills/ must not be a symlink")], []

    for child in sorted(skills_dir.iterdir()):
        if child.name != "phone-lab":
            violations.append(
                SkillViolation(
                    "layout_extra_skill_dir",
                    f"skills/{child.name}",
                    "only canonical skills/phone-lab/ is permitted under skills/",
                )
            )

    skill_root = root / SKILL_ROOT_REL
    if not skill_root.exists() or not skill_root.is_dir():
        violations.append(SkillViolation("layout_missing_dir", SKILL_ROOT_REL, "missing canonical skill directory"))
        return violations, []
    if skill_root.is_symlink():
        violations.append(SkillViolation("layout_symlink", SKILL_ROOT_REL, "skills/phone-lab must not be a symlink"))
        return violations, []

    discovered_files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(skill_root, followlinks=False):
        dp = Path(dirpath)
        rel_dir = dp.relative_to(root).as_posix()
        for dn in sorted(dirnames):
            sub = dp / dn
            sub_rel = f"{rel_dir}/{dn}"
            if sub.is_symlink():
                violations.append(SkillViolation("layout_symlink", sub_rel, "internal symlink directory forbidden"))
                continue
            if sub_rel != f"{SKILL_ROOT_REL}/references":
                violations.append(SkillViolation("layout_nested_dir", sub_rel, "unexpected nested directory in skill payload"))
        for fn in sorted(filenames):
            fp = dp / fn
            f_rel = f"{rel_dir}/{fn}"
            if fp.is_symlink():
                violations.append(SkillViolation("layout_symlink", f_rel, "internal symlink file forbidden"))
                continue
            st = fp.lstat()
            if st.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
                violations.append(SkillViolation("layout_executable_bit", f_rel, "executable bit forbidden on skill files"))
            discovered_files.append(f_rel)

    found_set = set(discovered_files)
    for missing in sorted(EXPECTED_SKILL_FILES - found_set):
        violations.append(SkillViolation("layout_missing_file", missing, "required canonical skill file missing"))
    for extra in sorted(found_set - EXPECTED_SKILL_FILES):
        violations.append(SkillViolation("layout_extra_file", extra, "unexpected extra file in skills/phone-lab/"))
    return violations, sorted(found_set & EXPECTED_SKILL_FILES)


def _check_links_and_orphans(
    root: Path,
    texts: dict[str, str],
) -> list[SkillViolation]:
    violations: list[SkillViolation] = []
    skill_root_abs = (root / SKILL_ROOT_REL).resolve()
    heading_cache: dict[str, set[str]] = {rel: _collect_headings(t) for rel, t in texts.items()}
    skill_md_linked_refs: set[str] = set()

    for rel, text in sorted(texts.items()):
        stripped = _strip_fenced_blocks(text)
        links: list[tuple[int, str]] = []
        for lineno, line in enumerate(stripped.splitlines(), 1):
            no_code = _strip_inline_code(line)
            for m in _MD_LINK_RE.finditer(no_code):
                links.append((lineno, m.group(1)))
            m_def = _MD_REF_DEF_RE.match(no_code)
            if m_def:
                links.append((lineno, m_def.group(1)))

        file_dir = (root / rel).parent.resolve()
        for lineno, raw_target in links:
            target = raw_target.strip()
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            if "\\" in target:
                violations.append(SkillViolation("link_backslash", rel, f"backslash in link target {target!r}", lineno))
                continue
            if target.startswith(("file://", "/")) or _WINDOWS_DRIVE_RE.match(target):
                violations.append(SkillViolation("link_absolute", rel, f"absolute local link forbidden: {target!r}", lineno))
                continue
            path_part, sep, anchor = target.partition("#")
            if path_part == "":
                target_rel = rel
            else:
                resolved = (file_dir / path_part).resolve()
                try:
                    resolved.relative_to(skill_root_abs)
                except ValueError:
                    violations.append(
                        SkillViolation("link_escaping", rel, f"link escapes skills/phone-lab/: {target!r}", lineno)
                    )
                    continue
                target_rel = resolved.relative_to(root.resolve()).as_posix()
                if target_rel not in texts:
                    violations.append(
                        SkillViolation("link_broken", rel, f"broken relative link {target!r}", lineno)
                    )
                    continue
                if rel == SKILL_MD_REL and target_rel in REFERENCE_FILES:
                    skill_md_linked_refs.add(target_rel)
            if sep and anchor:
                slug = anchor.lower()
                if slug not in heading_cache.get(target_rel, set()):
                    violations.append(
                        SkillViolation("link_broken_anchor", rel, f"broken anchor #{anchor} in {target_rel}", lineno)
                    )

    if SKILL_MD_REL in texts:
        for ref_rel in REFERENCE_FILES:
            if ref_rel in texts and ref_rel not in skill_md_linked_refs:
                violations.append(
                    SkillViolation(
                        "orphan_reference",
                        ref_rel,
                        "reference file is not linked from skills/phone-lab/SKILL.md",
                    )
                )
    return violations


def _check_retired_links(root: Path) -> list[SkillViolation]:
    violations: list[SkillViolation] = []
    targets = list(EXPECTED_SKILL_FILES) + list(DOC_LINK_CHECK_FILES)
    for rel in targets:
        full = root / rel
        if not full.is_file() or full.is_symlink():
            continue
        try:
            text = full.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        stripped = _strip_fenced_blocks(text)
        for lineno, line in enumerate(stripped.splitlines(), 1):
            no_code = _strip_inline_code(line)
            for m in _MD_LINK_RE.finditer(no_code):
                link_target = m.group(1)
                low = link_target.lower()
                for marker in _RETIRED_LINK_MARKERS:
                    if marker.lower() in low:
                        violations.append(
                            SkillViolation(
                                "retired_skill_link",
                                rel,
                                f"live link to retired skill artifact {link_target!r}",
                                lineno,
                            )
                        )
                        break
    return violations


def _check_safety_block_alignment(root: Path) -> list[SkillViolation]:
    violations: list[SkillViolation] = []
    wf_path = root / "docs" / "workflow-recipes.md"
    skill_path = root / SKILL_MD_REL
    agents_path = root / "AGENTS.md"
    if not (wf_path.is_file() and skill_path.is_file() and agents_path.is_file()):
        return violations
    try:
        src_block = gen_agent_guide.extract_marked_block(
            wf_path.read_text(encoding="utf-8"),
            gen_agent_guide.MARKER_SAFETY_CONTRACT,
            source="docs/workflow-recipes.md",
        )
    except ValueError as exc:
        return [SkillViolation("markers_invalid", "docs/workflow-recipes.md", str(exc))]

    for target_rel, target_path in ((SKILL_MD_REL, skill_path), ("AGENTS.md", agents_path)):
        try:
            dst_block = gen_agent_guide.extract_marked_block(
                target_path.read_text(encoding="utf-8"),
                gen_agent_guide.MARKER_GENERATED_SAFETY,
                source=target_rel,
            )
        except ValueError as exc:
            violations.append(SkillViolation("markers_invalid", target_rel, str(exc)))
            continue
        if dst_block != src_block:
            violations.append(
                SkillViolation(
                    "safety_block_mismatch",
                    target_rel,
                    "generated safety contract block does not match docs/workflow-recipes.md byte-for-byte",
                )
            )
    return violations


def _count_skill_md_command_patterns(skill_text: str) -> int:
    count = 0
    for _, code in _extract_shell_blocks(skill_text):
        for _, line in _join_continuations(code):
            if line and not line.startswith("#"):
                count += 1
    return count


def validate_repo(root: str | Path = REPO_ROOT) -> list[SkillViolation]:
    """Run all non-mutating skill checks against `root` and return list of violations."""
    root_path = Path(root).resolve()
    violations: list[SkillViolation] = []

    # 1. Exact directory layout, symlinks, executable bits
    layout_viols, existing_skill_files = _check_layout(root_path)
    violations.extend(layout_viols)

    # 2. Encoding, LF, and size budgets
    texts: dict[str, str] = {}
    total_bytes = 0
    for rel in existing_skill_files:
        raw = (root_path / rel).read_bytes()
        total_bytes += len(raw)
        if raw.startswith(b"\xef\xbb\xbf"):
            violations.append(SkillViolation("encoding_bom", rel, "UTF-8 BOM forbidden"))
            raw = raw[3:]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            violations.append(SkillViolation("encoding_utf8", rel, f"invalid UTF-8: {exc}"))
            continue
        if "\r" in text:
            violations.append(SkillViolation("encoding_crlf", rel, "CRLF/CR line endings forbidden; use LF only"))
            text = text.replace("\r\n", "\n").replace("\r", "\n")
        texts[rel] = text

        line_count = len(text.splitlines())
        byte_count = len(raw)
        if rel == SKILL_MD_REL:
            if line_count > SKILL_MD_MAX_LINES:
                violations.append(
                    SkillViolation(
                        "budget_skill_lines",
                        rel,
                        f"SKILL.md line count {line_count} exceeds limit {SKILL_MD_MAX_LINES}",
                    )
                )
            if byte_count > SKILL_MD_MAX_BYTES:
                violations.append(
                    SkillViolation(
                        "budget_skill_bytes",
                        rel,
                        f"SKILL.md byte size {byte_count} exceeds limit {SKILL_MD_MAX_BYTES}",
                    )
                )
        else:
            if line_count > REF_MAX_LINES:
                violations.append(
                    SkillViolation(
                        "budget_ref_lines",
                        rel,
                        f"reference line count {line_count} exceeds limit {REF_MAX_LINES}",
                    )
                )
            if byte_count > REF_MAX_BYTES:
                violations.append(
                    SkillViolation(
                        "budget_ref_bytes",
                        rel,
                        f"reference byte size {byte_count} exceeds limit {REF_MAX_BYTES}",
                    )
                )

    if total_bytes > TOTAL_PAYLOAD_MAX_BYTES:
        violations.append(
            SkillViolation(
                "budget_total_bytes",
                SKILL_ROOT_REL,
                f"total payload size {total_bytes} bytes exceeds limit {TOTAL_PAYLOAD_MAX_BYTES}",
            )
        )

    # 3. Strict 2-field YAML frontmatter & command pattern cap on SKILL.md
    if SKILL_MD_REL in texts:
        _, fm_viols = parse_strict_frontmatter(SKILL_MD_REL, texts[SKILL_MD_REL])
        violations.extend(fm_viols)
        pattern_count = _count_skill_md_command_patterns(texts[SKILL_MD_REL])
        if pattern_count > SKILL_MD_MAX_COMMAND_PATTERNS:
            violations.append(
                SkillViolation(
                    "skill_pattern_count",
                    SKILL_MD_REL,
                    f"SKILL.md has {pattern_count} command patterns (limit {SKILL_MD_MAX_COMMAND_PATTERNS})",
                )
            )

    # 4. Byte-identical safety block check across source doc, SKILL.md, and AGENTS.md
    violations.extend(_check_safety_block_alignment(root_path))

    # 5. In-memory shared generator parity across all managed targets
    expected_map, gen_errors = gen_agent_guide.render_all_targets(root_path)
    if gen_errors:
        for err in gen_errors:
            violations.append(SkillViolation("markers_invalid", SKILL_ROOT_REL, err))
    else:
        for rel, expected in expected_map.items():
            full = root_path / rel
            if not full.is_file():
                violations.append(SkillViolation("generated_drift", rel, f"missing managed output {rel}"))
                continue
            try:
                actual = full.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            if actual != expected:
                violations.append(
                    SkillViolation(
                        "generated_drift",
                        rel,
                        f"{rel} differs from shared generator output (run: python3 tools/gen_agent_guide.py --write)",
                    )
                )

    # 6. Links, anchors, and orphan references
    violations.extend(_check_links_and_orphans(root_path, texts))

    # 7. Retired skill live-link guard
    violations.extend(_check_retired_links(root_path))

    # 8. Registry coverage, fingerprint, and production constants
    parser = build_parser(raise_on_error=True)
    parity_errors = verify_typed_spec_parity(parser)
    for err in parity_errors:
        violations.append(SkillViolation("registry_coverage", "phonelab/registry.py", err))
    payload = build_describe_payload(parser)
    fingerprint = gen_agent_guide.compute_describe_fingerprint(payload)
    cmd_ref = "skills/phone-lab/references/commands.md"
    if cmd_ref in texts:
        cmd_text = texts[cmd_ref]
        if fingerprint not in cmd_text:
            violations.append(
                SkillViolation("registry_fingerprint", cmd_ref, f"missing current --describe SHA-256 {fingerprint}")
            )
        expected_count_token = f"**{payload['command_count']}**"
        if expected_count_token not in cmd_text:
            violations.append(
                SkillViolation(
                    "registry_command_count",
                    cmd_ref,
                    f"missing live command count {payload['command_count']}",
                )
            )
        for cmd in payload["commands"]:
            if f"`{cmd['command']}`" not in cmd_text:
                violations.append(
                    SkillViolation(
                        "registry_coverage",
                        cmd_ref,
                        f"missing registered command `{cmd['command']}`",
                    )
                )

    sessions_ref = "skills/phone-lab/references/sessions-handoffs.md"
    if sessions_ref in texts:
        for code in VALID_HANDOFF_CODES:
            if code not in texts[sessions_ref]:
                violations.append(
                    SkillViolation("production_constants", sessions_ref, f"missing handoff code {code}")
                )
    evidence_ref = "skills/phone-lab/references/evidence-benchmarks.md"
    if evidence_ref in texts:
        for val in (*VALID_CLAIMS, *VALID_VERDICTS, *VALID_EVIDENCE_TIERS):
            if val not in texts[evidence_ref]:
                violations.append(
                    SkillViolation("production_constants", evidence_ref, f"missing evidence token {val!r}")
                )

    # 9. Offline CLI syntax & raw-ADB executable example checks across all 5 skill files
    for rel, text in sorted(texts.items()):
        for start_line, code in _extract_shell_blocks(text):
            violations.extend(validate_shell_command_block(rel, code, parser, start_line=start_line))

    # 10. Clean-room checks across payload & generator inputs
    scan_paths = sorted(set(existing_skill_files) | {p for p in GENERATOR_INPUT_FILES if (root_path / p).is_file()})
    for rel in scan_paths:
        for v in check_cleanroom.scan_file(root_path, rel):
            violations.append(
                SkillViolation("cleanroom_violation", v.path, f"[{v.rule}] {v.detail}", v.line)
            )
    # Fail closed on non-allowlisted repo URLs or local workspace paths inside the public skill payload
    for rel, text in sorted(texts.items()):
        for lineno, line in enumerate(text.splitlines(), 1):
            for m_priv in _PRIVATE_REF_RE.finditer(line):
                repo_slug = (m_priv.group(1) or "").lower().rstrip(".")
                if repo_slug and (repo_slug in _ALLOWED_GITHUB_REPOS or repo_slug.endswith("/public-oss-proof-assets")):
                    continue
                violations.append(
                    SkillViolation(
                        "cleanroom_violation",
                        rel,
                        f"private/local repository reference {m_priv.group(0)!r} forbidden in public skill",
                        lineno,
                    )
                )

    return violations


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Validate skills/phone-lab/ without mutating any file.")
    ap.add_argument("--root", default=str(REPO_ROOT), help="repository root to validate")
    ap.add_argument("--json", action="store_true", help="emit structured JSON output")
    args = ap.parse_args(list(argv) if argv is not None else None)

    root = Path(args.root).resolve()
    violations = validate_repo(root)

    if args.json:
        print(
            json.dumps(
                {
                    "ok": len(violations) == 0,
                    "violation_count": len(violations),
                    "violations": [v.to_dict() for v in violations],
                },
                indent=2,
            )
        )
    elif violations:
        for v in violations:
            print(f"skill check violation: {v.format()}", file=sys.stderr)
        print(f"skill check FAILED ({len(violations)} violation(s))", file=sys.stderr)
    else:
        total = sum(len((root / rel).read_bytes()) for rel in EXPECTED_SKILL_FILES if (root / rel).is_file())
        print(f"skill check ok (0 violations; 5 files, {total} bytes)")
    return 0 if not violations else 1


if __name__ == "__main__":
    sys.exit(main())
