#!/usr/bin/env python3
"""Stdlib-only warning-only lint for raw `adb` invocations in scripts, docs, and transcripts.

Default behavior is warning-only (exits 0). Pass `--strict` to exit 1 when any
unexempted raw `adb` invocation is found.

Documented exceptions:
- Inline allow marker on the same line: `phonelab: allow-raw-adb` (optionally with reason)
- Documented read-only host queries: `adb devices`, `adb version`, `adb help`, `adb start-server`
- Sanctioned wrapper/checker files: `phonelab/adb.py`, `tools/lint_raw_adb.py`, `tools/check_cleanroom.py`
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent

_SCANNED_SUFFIXES = frozenset({".py", ".sh", ".bash", ".zsh", ".ps1", ".md", ".txt", ".log", ".jsonl"})
_EXEMPT_FILES = frozenset(
    {
        "phonelab/adb.py",
        "tools/lint_raw_adb.py",
        "tools/check_cleanroom.py",
    }
)
_ALLOW_MARKER_RE = re.compile(r"phonelab\s*:\s*allow-raw-adb\b", re.I)

# Concrete raw `adb` command verbs (shell/scripts/docs/transcripts).
_RAW_ADB_VERB_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])adb(?:\.exe)?\s+"
    r"(?:(?:-[sP]|-H|-L|-t)\s+\S+\s+)*"
    r"(shell|push|pull|install|install-multiple|uninstall|forward|reverse|reboot|root|unroot|"
    r"remount|exec-out|exec-in|bugreport|logcat|wait-for-device|connect|disconnect|pair|tcpip|"
    r"screencap|screenrecord|backup|restore|sideload|emu|getprop|setprop)\b"
)

# Documented read-only / host-level exceptions.
_SAFE_READONLY_ADB_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])adb(?:\.exe)?\s+"
    r"(?:(?:-[sP]|-H|-L|-t)\s+\S+\s+)*"
    r"(devices|version|help|start-server)\b"
)

# Subprocess list invocation in Python scripts: subprocess.run(["adb", ...])
_PY_SUBPROCESS_ADB_RE = re.compile(
    r"""subprocess\.(?:run|Popen|check_output|check_call|call)\s*\(\s*\[\s*["']adb(?:\.exe)?["']\s*,\s*["']([A-Za-z0-9_-]+)["']"""
)

_SAFE_VERBS = frozenset({"devices", "version", "help", "start-server"})


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    verb: str
    exempted: bool
    reason: str

    def format(self) -> str:
        prefix = "exempted" if self.exempted else "warning"
        return f"{prefix}: {self.path}:{self.line}: [{self.rule}] raw adb '{self.verb}' ({self.reason})"

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "line": self.line,
            "rule": self.rule,
            "verb": self.verb,
            "exempted": self.exempted,
            "reason": self.reason,
        }


def _list_candidate_files(root: Path, targets: Sequence[str] | None = None) -> list[str]:
    if targets:
        found: list[str] = []
        for raw in targets:
            target = Path(raw)
            if not target.is_absolute():
                target = root / target
            if target.is_file():
                try:
                    found.append(target.resolve().relative_to(root).as_posix())
                except ValueError:
                    found.append(str(target))
            elif target.is_dir():
                for dirpath, dirnames, filenames in os.walk(target):
                    dirnames[:] = [d for d in dirnames if d not in {".git", "__pycache__", ".venv", "node_modules"}]
                    for fn in filenames:
                        p = Path(dirpath) / fn
                        try:
                            found.append(p.resolve().relative_to(root).as_posix())
                        except ValueError:
                            found.append(str(p))
        return sorted(set(found))

    if (root / ".git").exists():
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0:
            raw = proc.stdout.decode("utf-8", errors="replace")
            return sorted({p for p in raw.split("\x00") if p and (root / p).is_file()})

    found_all: list[str] = []
    skip_dirs = {".git", "__pycache__", ".venv", "node_modules"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fn in filenames:
            p = Path(dirpath) / fn
            found_all.append(p.relative_to(root).as_posix())
    return sorted(found_all)


def scan_text(rel_path: str, text: str) -> list[Finding]:
    """Scan file text for raw `adb` invocations and return warnings + exempted hits."""
    if rel_path in _EXEMPT_FILES:
        return []
    findings: list[Finding] = []
    is_python = PurePosixPath(rel_path).suffix.lower() == ".py"

    for lineno, line in enumerate(text.splitlines(), 1):
        has_marker = bool(_ALLOW_MARKER_RE.search(line))
        seen_spans: set[tuple[int, int]] = set()

        for match in _RAW_ADB_VERB_RE.finditer(line):
            span = match.span()
            if span in seen_spans:
                continue
            seen_spans.add(span)
            verb = match.group(1)
            # Avoid matching `python3 -m phonelab ...` prose that merely quotes a flag name
            if has_marker:
                findings.append(
                    Finding(rel_path, lineno, "raw_adb", verb, True, "inline allow marker")
                )
            else:
                findings.append(
                    Finding(
                        rel_path,
                        lineno,
                        "raw_adb",
                        verb,
                        False,
                        "prefer typed `phonelab` command or add `phonelab: allow-raw-adb`",
                    )
                )

        if is_python:
            for match in _PY_SUBPROCESS_ADB_RE.finditer(line):
                verb = match.group(1)
                if verb in _SAFE_VERBS:
                    findings.append(
                        Finding(rel_path, lineno, "raw_adb_readonly", verb, True, "documented read-only exception")
                    )
                elif has_marker:
                    findings.append(
                        Finding(rel_path, lineno, "raw_adb_subprocess", verb, True, "inline allow marker")
                    )
                else:
                    findings.append(
                        Finding(
                            rel_path,
                            lineno,
                            "raw_adb_subprocess",
                            verb,
                            False,
                            "prefer `phonelab.adb.Adb` or add `phonelab: allow-raw-adb`",
                        )
                    )

        for match in _SAFE_READONLY_ADB_RE.finditer(line):
            verb = match.group(1)
            if not is_python or not _PY_SUBPROCESS_ADB_RE.search(line):
                findings.append(
                    Finding(rel_path, lineno, "raw_adb_readonly", verb, True, "documented read-only exception")
                )

    return findings


def scan_tree(
    root: str | Path = REPO_ROOT,
    *,
    targets: Sequence[str] | None = None,
    files: Iterable[str] | None = None,
) -> list[Finding]:
    root_path = Path(root).resolve()
    rel_files = sorted(files) if files is not None else _list_candidate_files(root_path, targets)
    findings: list[Finding] = []
    for rel in rel_files:
        if rel in _EXEMPT_FILES:
            continue
        p = Path(rel)
        if p.suffix.lower() not in _SCANNED_SUFFIXES:
            continue
        full = p if p.is_absolute() else root_path / rel
        if not full.is_file() or full.is_symlink():
            continue
        try:
            raw = full.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="replace")
        findings.extend(scan_text(rel, text))
    return findings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Warning-only lint for raw `adb` invocations (exits 0 by default; --strict exits 1)."
    )
    parser.add_argument("paths", nargs="*", help="optional files or directories to scan (default: tracked repo files)")
    parser.add_argument("--root", default=str(REPO_ROOT), help="repository or directory root")
    parser.add_argument("--strict", action="store_true", help="exit 1 when unexempted raw adb invocations are found")
    parser.add_argument("--json", action="store_true", help="emit structured JSON report")
    parser.add_argument("--show-exempted", action="store_true", help="also print exempted findings in text output")
    args = parser.parse_args(list(argv) if argv is not None else None)

    findings = scan_tree(args.root, targets=args.paths or None)
    warnings = [f for f in findings if not f.exempted]
    exempted = [f for f in findings if f.exempted]

    if args.json:
        print(
            json.dumps(
                {
                    "ok": len(warnings) == 0 if args.strict else True,
                    "strict": bool(args.strict),
                    "warning_count": len(warnings),
                    "exempted_count": len(exempted),
                    "warnings": [f.to_dict() for f in warnings],
                    "exempted": [f.to_dict() for f in exempted],
                },
                indent=2,
            )
        )
    else:
        for item in warnings:
            print(item.format(), file=sys.stderr)
        if args.show_exempted:
            for item in exempted:
                print(item.format(), file=sys.stderr)
        mode = "strict" if args.strict else "warning-only"
        print(
            f"raw-adb lint ({mode}): {len(warnings)} warning(s), {len(exempted)} exempted"
        )

    if args.strict and warnings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
