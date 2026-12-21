# Installing the `phone-lab` Skill

This guide covers standalone installation of [`skills/phone-lab/`](../skills/phone-lab/SKILL.md)
and trusted runtime provisioning for the `phone-lab` CLI. **Skill installation and CLI
provisioning are separate steps**: the skill ships zero bundled scripts, zero installer CLI, zero
MCP server, and zero background daemon.

## 1. CLI Provisioning (Trusted Runtime)

The skill requires a trusted Python 3.11+ interpreter that can import `phonelab`. Note that
`pyproject.toml` defines a `phonelab` console entry point for convenience, but the portable skill
recipes assume **no** console entry point, editable install, or `pipx` setup.

### Why plain `python3 -m phonelab` is unsafe from untrusted directories

In Python, `python -m <module>` inserts the **current working directory (`""` / cwd) ahead of
`PYTHONPATH`** on `sys.path`. Setting `PYTHONPATH` alone does **not** prevent a decoy `phonelab/`
package in the caller's working directory from shadowing the real CLI.

### Option A (Recommended): Trusted interpreter with safe-path isolation (`-P` / `PYTHONSAFEPATH=1`)

Install `phone-lab` into a trusted virtual environment or system/user Python environment, then
verify discovery with **`-P`** (or `PYTHONSAFEPATH=1` on Python 3.11+). `-P` blocks the cwd decoy
on `sys.path[0]` while **preserving** the caller's cwd (so cwd-sensitive `lock run` workloads and
relative output paths keep working) and **preserving** user-site and virtualenv package lookup:

```bash
# Replace with your trusted absolute Python interpreter path
TRUSTED_PYTHON="/path/to/trusted/python3"

"$TRUSTED_PYTHON" -P -m phonelab --describe
# Equivalent via environment variable (Python 3.11+):
PYTHONSAFEPATH=1 "$TRUSTED_PYTHON" -m phonelab --describe
```

For system or dedicated-venv installs where user-site packages must be ignored as well, `-I`
(isolated mode) also blocks `PYTHONPATH`, `PYTHONHOME`, user-site packages, and cwd. Note that
`-I` **disables** `--user` site-packages; prefer `-P` if you installed with `pip install --user`.

### Option B: Explicit absolute checkout (`PHONE_LAB_ROOT`)

When running directly from a trusted repository checkout without installing into site-packages,
set `PHONE_LAB_ROOT` to an absolute path and pass it via `PYTHONPATH` **together with `-P`**
(`PYTHONSAFEPATH=1`). Because `-P` removes cwd from `sys.path[0]`, a decoy `phonelab/` in the
caller's directory cannot shadow `$PHONE_LAB_ROOT`, **and** the caller's cwd stays intact for
relative arguments and cwd-sensitive `lock run` workloads:

```bash
TRUSTED_PYTHON="/path/to/trusted/python3"
PHONE_LAB_ROOT="/path/to/phone-lab-checkout"

PYTHONPATH="$PHONE_LAB_ROOT" "$TRUSTED_PYTHON" -P -m phonelab --describe
```

If an operator ever uses a subshell `cd "$PHONE_LAB_ROOT"` fallback (for example with plain
`-m` on an older launcher without `-P`), **resolve caller-relative artifact and workload paths to
absolute paths before entering the subshell**, and avoid it for cwd-sensitive `lock run` workloads:

```bash
OUT_PATH="$(pwd)/capture.png"
(cd "$PHONE_LAB_ROOT" && "$TRUSTED_PYTHON" -m phonelab --device <alias> capture --out "$OUT_PATH" --json)
```

### Trust & incompatibility rules

- Never run plain `python3 -m phonelab` from an untrusted or foreign repository directory.
- Never infer `PHONE_LAB_ROOT` from the skill installation directory.
- Keep **one** trusted runtime throughout a session.
- If `--describe` fails or reports an incompatible schema/command, stop and report setup guidance.
  Do not search sibling repositories, install software, guess flags, or fall back to raw `adb`.

## 2. Installing the Skill Payload

The canonical payload is the 5-file directory `skills/phone-lab/` (with `SKILL.md` and
`references/{commands,workflows,sessions-handoffs,evidence-benchmarks}.md`).

### Full-directory copy (most portable)

Verify your harness's configured skill root first, then copy the full directory (preserving all 5
files and avoiding extra files or executable bits):

```bash
SKILL_ROOT="/path/to/harness/skills"
mkdir -p "$SKILL_ROOT"
rm -rf "$SKILL_ROOT/phone-lab"
cp -R "skills/phone-lab" "$SKILL_ROOT/phone-lab"
```

### Trusted root symlink (where supported)

On harnesses that follow root-level directory symlinks, link the whole `skills/phone-lab` directory
rather than individual files inside it (internal symlinks are rejected by `tools/check_skill.py`):

```bash
SKILL_ROOT="/path/to/harness/skills"
mkdir -p "$SKILL_ROOT"
ln -sfn "/path/to/phone-lab-checkout/skills/phone-lab" "$SKILL_ROOT/phone-lab"
```

### Refresh and removal

- **Refresh (copy):** Re-run the full-directory copy command after pulling updates so stale
  references are removed.
- **Refresh (symlink):** Pull updates in the trusted checkout; no relink is needed.
- **Removal:** Delete `$SKILL_ROOT/phone-lab` (`rm -rf "$SKILL_ROOT/phone-lab"` for copies or
  `rm "$SKILL_ROOT/phone-lab"` for symlinks).

### Optional instruction-file pointers vs native activation

Adding a short pointer in a harness instruction file (such as `AGENTS.md` or `CLAUDE.md`) helps
operators find the skill manually, but does **not** substitute for native skill discovery and
frontmatter activation. Keep native activation tested separately per harness.

## 3. Discovery Smoke Tests

From a **foreign directory** (ideally containing spaces in its path and no `phone-lab` checkout):

1. Verify the installed directory contains exactly the 5 expected files (`SKILL.md` + 4 files
   under `references/`), zero internal symlinks, and zero executable bits.
2. Confirm your harness discovers `phone-lab` and reads the exact frontmatter `name: phone-lab`.
3. Confirm safe-path runtime discovery works even with a decoy `phonelab/` directory in cwd:
   ```bash
   "$TRUSTED_PYTHON" -P -m phonelab --describe
   ```
4. Prompt the harness with one lab-device task (expect activation and selective reading of one
   reference) and one JVM-only / layout-only task (expect no activation).

## 4. Harness Compatibility Status

All harnesses are tracked individually and remain `untested` until the frozen 20-prompt
dual-harness routing evaluation executes before PR merge:

| Harness | Discovery / Activation Status | Notes |
| --- | --- | --- |
| Antigravity | `untested` | Pending 20-prompt behavioral routing run |
| Codex | `untested` | Pending 20-prompt behavioral routing run |
| Claude Code | `untested` | Pending 20-prompt behavioral routing run |
| Cursor | `untested` | Pending 20-prompt behavioral routing run |
| Pi | `untested` | Pending 20-prompt behavioral routing run |
| OpenClaw | `untested` | Pending 20-prompt behavioral routing run |
