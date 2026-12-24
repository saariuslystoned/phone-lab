# Canonical Recipes and Proof Manifests

Machine-readable contracts for agents and proof pipelines. They describe existing `phonelab`
commands and add no runtime behavior.

| File | Purpose |
| --- | --- |
| [`recipes.json`](recipes.json) | Covered operations, helper dispositions, and bypass triggers |
| [`recipes.schema.json`](recipes.schema.json) | Schema for `recipes.json` |
| [`proof-manifest.schema.json`](proof-manifest.schema.json) | Schema for proof manifests |
| [`proof-manifest.example.json`](proof-manifest.example.json) | Synthetic manifest |

```bash
python3 tools/check_recipes.py
python3 tools/check_recipes.py --manifest <manifest.json>
```

`tools/gen_agent_guide.py` renders parts of `skills/phone-lab/` from `recipes.json`. After editing
it, run `python3 tools/gen_agent_guide.py --write`.

## Operations

Each entry in `operations` lists its commands and Python entry points, allowed roles, required
artifacts, and failure policy.

- **Roles are set per command.** An operation can allow `personal` while some of its commands are
  `lab`-only. A `personal` device never gets a command that runs a child command or device shell
  script, such as `exec` or `lock run`.
- **`role_enforcement` says who checks.** `cli`: the command refuses other roles itself. `recipe`:
  the CLI does **not** check, so the caller must (`bench`, `faults wrap`, `stage-driver`, and
  `rm-staged`). `none`: both roles are allowed.
- **Required artifacts are always private.** Keep them in the git-ignored run directory.
- **`failure_policy`** maps exit codes, and states reported in the output, to one action:

| Action | Meaning |
| --- | --- |
| `fix_invocation` | Correct the arguments or selector before running again. |
| `stop_and_report` | Stop and report the error; do not retry blindly. |
| `fail_gate` | The check failed. Do not continue or claim success. |
| `treat_as_unavailable` | There is no evidence either way; never report a pass or a zero. |
| `wait_or_reconcile` | Wait for the holder, or inspect `lock status` and reconcile. |
| `handoff_to_owner` | Relay the `WAIT_*` code and its resume instruction, then pause. |

## Helper dispositions

`clusters` sorts common helper-script operations into `REUSE`, `EXTEND`, `PRIVATE`, and
`UNRESOLVED`. Every item is `provisional_pending_replay`: none of them has been checked against real
helper scripts here, so this file is not grounds for deleting one.

## Proof manifests

A proof manifest lists helper files that still do a covered operation outside `phone-lab`. An empty
`entries` list means there are none. Every field is required:

| Field | Rule |
| --- | --- |
| `relative_path` | POSIX path relative to the proof root; no absolute paths, `..`, or wildcards |
| `sha256` | Lowercase SHA-256 of the file |
| `operation` | An operation `id` from `recipes.json` |
| `reason` | `missing_capability`, `parity_unverified`, `upstream_defect`, or `migration_pending` |
| `linked_issue` | `#123` or `owner/repo#123` |
| `owner` | Accountable handle, not an email address |
| `expiry` | UTC time such as `2027-03-31T00:00:00Z`; the entry is invalid from that moment |

A JSON Schema cannot compare `expiry` with the clock. Use `tools/check_recipes.py`, or repeat the
extra rules in the schema's `description`. The validator does not open the listed files, check their
hashes, or check that an issue is still open; the pipeline that owns the proof directory does that.

Real manifests can name private files and repositories. Keep them out of this repository.
