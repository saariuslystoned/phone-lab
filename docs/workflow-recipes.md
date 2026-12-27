# phone-lab Workflow Recipes

Concise recipes using typed `phonelab` commands only. See [`agent-guide.md`](agent-guide.md)
for the generated command catalog, [`session-journals.md`](session-journals.md) for lease
and recovery guarantees, and [`recipes/`](recipes/README.md) for the machine-readable operations,
roles, artifacts, and failure policies.

## Safety Contract

Authoritative safety rules injected byte-identically into `skills/phone-lab/SKILL.md` and
`AGENTS.md` by `tools/gen_agent_guide.py`.

<!-- BEGIN:SAFETY_CONTRACT -->
- `PL-SAFE-01`: **Authorization & role:** Ask when target or workload authority is missing. Unlisted devices default to `role: "personal"`; unknown roles fail closed (exit `3`). Destructive ops, provisioning, fastboot, `lock run` child commands, `exec`, and `push` are `lab`-role only.
- `PL-SAFE-02`: **Unambiguous selection:** Pass explicit `--device <alias>`, `--model <model>`, or `--serial <serial>` when multiple devices attach. Never implicitly select `emulator-*`, mix conflicting selectors, or log/commit real serials or local paths.
- `PL-SAFE-03`: **Single-host leases:** Use `lock run` for bounded work and `lock acquire --session` (renew/release) for multi-turn ownership. Never bypass active leases or covered mutations with raw `adb`, expose tokens, or alter security settings/Play Protect/PIN keyguards.
- `PL-SAFE-04`: **Journals & recovery:** Preserve owner edits and journal restoration bounds (never promise restoration of uncovered mutations). Stop on quarantine; inspect `lock status` and use `lock reconcile` after verifying idle state.
- `PL-SAFE-05`: **Exit-20 handoffs:** On exit `20` (`WAIT_UNLOCK`, `WAIT_AUTH`, `WAIT_USB_REPLUG`, `WAIT_RSA`, `WAIT_SETUP_WIZARD`, `WAIT_RESTORE`), relay the exact reason and resume action, pause for the owner, and retry at most once after confirmation.
- `PL-SAFE-06`: **Evidence & benchmarks:** Keep `claim`, `verdict`, and `evidence_tier` distinct. Never upgrade `unavailable`/inconclusive non-root evidence to `verified`. Comparative claims require session receipts and seeded ABBA/BAAB blocks (`< 2` valid blocks = `insufficient_data`, no winner).
- `PL-SAFE-07`: **Clean-room boundary:** Never emit/commit real serials, IMEIs, MACs, LAN `IP:port`, alias maps, `/proc/<pid>/maps` dumps, user home paths, vendor blobs, proprietary captures, or private repo refs.
<!-- END:SAFETY_CONTRACT -->

<!-- BEGIN:SKILL_WORKFLOWS -->
## 1. Discover and Select a Device

List attached ADB, fastboot, and configured pool devices with lock/quarantine state:

```bash
python3 -m phonelab devices --pool --json
```

Inspect active displays on one explicitly selected device (order-independent global flags):

```bash
python3 -m phonelab --device <alias> inventory --json
python3 -m phonelab inventory --device <alias> --json
```

Never pass conflicting selectors (`--device` + `--model` + `--serial`). Never log raw serials.

## 2. Exclusive Bounded-Wait Runs (`lock run`)

Use `lock run` for self-contained commands on **`role: "lab"`** devices. It acquires a single-host
kernel lock, renews heartbeats, opens a durable `0o600` session journal, verifies process-group
quiescence, and restores journaled changes on exit or cancellation:

```bash
python3 -m phonelab lock run --device <alias> --wait-timeout 30 --ttl 60 --workload bench -- \
  python3 -m phonelab --device <alias> capture --display active --assert-nonblack --json
```

Unlisted devices default to `role: "personal"` and fail closed (exit `3`) for `lock run`. See
[`provisioning.md`](provisioning.md).

## 3. Persistent Multi-Turn Sessions (`lock acquire --session`)

Use a persistent session journal when an agent spans multiple turns:

```bash
python3 -m phonelab lock acquire --device <alias> --session --owner <owner> --ttl 900 --json
python3 -m phonelab lock renew --device <alias> --owner <owner> --ttl 900 --json
# ... run guarded commands with the same --owner ...
python3 -m phonelab lock release --device <alias> --owner <owner> --json
```

The lease outlives the shell that acquired it: without `--pid` it tracks no process and lasts until
`release` or TTL expiry, which quarantines the device. Pass `--pid` only for a process that lives as
long as the work. Add `--wait-timeout <seconds>` to `lock acquire` to wait for another owner's release.

Renew roughly every `300` seconds (one-third of TTL). A nested `lock run` inside an active
`--session` opens a child journal and never finalizes the outer session.

## 4. Visual Capture, Recording, and Offline Comparison

```bash
python3 -m phonelab --device <alias> capture --display active --assert-nonblack --json
python3 -m phonelab --device <alias> record --display active --duration 15 --json
python3 -m phonelab ssim ref.png cand.png --min-ssim 0.95 --json
```

Keep raw PNGs and MP4s local under `runs/phone-lab-runs/<device-tag>/`.

## 5. UI Tree, Marks, and Guarded Driving

Inspect elements by logical display id, render numbered marks, and tap with a stale-overlay guard:

```bash
python3 -m phonelab --device <alias> tree 0 --json
python3 -m phonelab --device <alias> marks 0 --json
python3 -m phonelab --device <alias> tap 0 '#3' --expect-ref <ref> --owner <owner> --json
```

When no accessibility tree is available, use normalized coordinates or typed gestures:

```bash
python3 -m phonelab --device <alias> tap --pct 0.5,0.45 --display active --owner <owner> --json
python3 -m phonelab --device <alias> swipe --from-pct 0.5,0.8 --to-pct 0.5,0.2 --display active --owner <owner> --json
python3 -m phonelab --device <alias> key KEYCODE_BACK --display active --owner <owner> --json
```

Pass `--fallback-uiautomator` or `--no-fallback` on `tree`/`tap` when controlling fallback behavior.

## 6. Non-Root Runtime Evidence (`check-maps --evidence`)

In `--evidence` mode, `check-maps` never escalates with `su` and separates `claim`, `verdict`,
and `evidence_tier`:

```bash
# Strict: exits non-zero when maps access is denied (unavailable) or fallback is detected (exit 3)
python3 -m phonelab --device <alias> check-maps com.example.app libdriver.so \
  --evidence --claim library_loaded --json

# Best-effort: exits 0 on unavailable while keeping verified=false (fallback still exits 3)
python3 -m phonelab --device <alias> check-maps com.example.app libdriver.so \
  --evidence --claim library_loaded --best-effort --json
```

Expected non-root `MAPS_ACCESS_DENIED` events are recorded with outcome `maps_denied` in local
invocation telemetry so they do not inflate CLI `error` counts. See
[`extension-boundary.md`](extension-boundary.md) and [`benchmark-recipe.md`](benchmark-recipe.md).

## 7. Vitals, Benchmarks, and Fault Deltas

```bash
# Preflight GPU health and baseline vitals
python3 -m phonelab --device <alias> faults check-gpu --json
python3 -m phonelab --device <alias> vitals --json

# Capture before/after fault snapshots and diff offline
python3 -m phonelab --device <alias> faults snapshot --out before.json --json
python3 -m phonelab --device <alias> bench \
  --wait-cool 40 --max-bat 36 --require-unplugged --json -- <workload-cmd>
python3 -m phonelab --device <alias> faults snapshot --out after.json --json
python3 -m phonelab faults diff before.json after.json --json
```

`faults diff` covers the whole window between the two snapshots, using device time:

- `CLEAN` means the retained logcat reaches back to `before.json`. If a buffer rolled over, was
  cleared, or was read with a short `--logcat-lines` tail, the result is `GAP_DETECTED` (exit `3`)
  and `logcat.gap_reason` says why. Snapshots saved by older versions also report a gap.
- `warnings` lists new dropbox tags that are not crashes, ANRs, or tombstones (for example a
  subsystem restart). They never change the status by themselves.
- Vendor hang patterns belong in a private JSON table, not in this repository. Pass it with
  `--signatures <table>.json` on `snapshot` (best for long runs) or on `diff`.
- Environment-variable dumps are skipped and never stored (`logcat.env_lines_excluded` counts them).
  Snapshots still contain raw app logs: keep them private.
- `faults check-gpu` prints `degraded=True` when no GPU state was readable; that is not a pass.

To see faults on the telemetry timeline, pass the same table to `telemetry run`. Each `logcat` rule
hit becomes a marker at the time the line was logged, and `telemetry stamp` puts it on the nearest
frame. Dropbox times are not used because those entries are written late.

```bash
python3 -m phonelab --device <alias> telemetry run --driver-stats --signatures <table>.json --out <run-dir>
python3 -m phonelab telemetry stamp --timeline <run-dir>/timeline.jsonl --frames-dir <frames> --out <stamped>
```

Driver rows that fail validation are counted in `driver_stats.dropped.rejected_rows`, by reason.

See [`benchmark-recipe.md`](benchmark-recipe.md) for the counterbalanced ABBA/BAAB evaluator and
session receipt format (`phonelab.session-receipt.v1`).

### Bounded device commands (`exec`)

Run any device shell command that could wedge the GPU or `adbd` through `exec`. Like `lock run`, it is
lab-only: the exact serial must be listed as `role: "lab"` in `pool.json`. It needs a lease you already
hold and always returns:

```bash
python3 -m phonelab --device <alias> exec --lock-owner <owner> --timeout 600 \
  --renew-lease --json -- '<device shell script>'
```

- One argument after `--` is a device shell script; several arguments are one command, quoted verbatim.
- The device sends SIGTERM at `--timeout` and SIGKILL `--kill-after` later; the host stops waiting at
  `--timeout` + `--host-grace`. Failed side-channel probes end a wedged run in about 35 s by default.
- An aborted run (timeout, stall, lost lease, Ctrl-C, SIGTERM) leaves no process behind, whatever process
  group it moved to; `remote_cleanup` reports the outcome. If the connection breaks, the device still ends
  the command at `--timeout`. Background processes survive a normal exit; an abort spares only those that
  were detached with `setsid`.
- Read `status` in the JSON result. A device command's own exit code passes through and can equal
  any code below, so the process exit code alone is ambiguous.

| `status` | Exit | Meaning |
| --- | --- | --- |
| `ok` / `nonzero` | command's own | The command finished. |
| `role_denied` | `3` | The exact serial is not listed as `role: "lab"` (personal, unlisted, or unknown role); nothing ran, with or without a lease. |
| `lock_error` | `4` | No matching lease (nothing ran), or the lease was lost and the command was stopped. |
| `timeout_killed` | `30` | `--timeout` expired; `timed_out_by` says which side stopped it. |
| `stall_timeout` | `31` | No output for `--stall-timeout` seconds while the device still answered. |
| `device_hung` | `32` | `--probe-failures` consecutive probes failed. |

`--recover-reboot` reboots on `device_hung` only, after checking the role and the lease again; the run
still exits `32`, with the outcome in `recovery`. The `faults` snapshot has no baseline, so its entries
can predate the command.

### File transfer (`push`, `pull`)

`push` copies one host file to a lab device. It passes the same gates as `exec`: the exact serial listed as
`role: "lab"`, then a lease you already hold:

```bash
python3 -m phonelab --device <alias> push ./bench /data/local/tmp/ --lock-owner <owner> --json
```

- Targets are plain file paths below `/data/local/tmp/` or `/sdcard/Download/`; a trailing `/` keeps the
  local file name. Any other path, `..`, and symlinks on the device are refused before anything is written.
- The copy replaces the target only after its SHA-256 matched, so an aborted push leaves the old file or the
  complete new one. File modes are kept.
- `--timeout` (default 120 s) limits the whole push; add `--renew-lease` for large files.

| `status` | Exit | Meaning |
| --- | --- | --- |
| `ok` | `0` | The target holds the verified file; see `bytes` and `sha256`. |
| `failed` | `1` | The copy failed, or its SHA-256 does not match (`reason` says which). |
| `role_denied` / `path_denied` | `3` | The device or the target path is not allowed; nothing was written. |
| `lock_error` | `4` | No matching lease (nothing ran), or the lease was lost and the push was stopped. |
| `timeout_killed` / `device_hung` | `30` / `32` | The push was stopped; `remote_cleanup` covers the partial copy. |

`pull <remote_path> <local_path>` copies the other way. It only reads from the device, so it works for every
role and takes a short lease by itself.

## 8. Structured Owner Handoffs (`exit 20`)

Stop and surface exit `20` handoffs directly to the human owner instead of retrying blindly:

| Code | Human Action |
| --- | --- |
| `WAIT_UNLOCK` | Unlock the device screen. |
| `WAIT_AUTH` | Complete biometric, PIN, passcode, or account prompt. |
| `WAIT_USB_REPLUG` | Replug the USB cable / restore transport. |
| `WAIT_RSA` | Accept the RSA host-key prompt on the device. |
| `WAIT_SETUP_WIZARD` | Finish the setup wizard. |
| `WAIT_RESTORE` | Inspect unresolved session journal before resuming. |

Each JSON handoff includes `handoff_code`, redacted `device`, `explanation`, and an idempotent
`resume_instruction`.

## 9. Contention, Quarantine, and Recovery

Inspect lock state and unresolved journals before taking action:

```bash
python3 -m phonelab lock status --device <alias> --json
```

Clear stale leases or quarantine only after confirming the device and workload state:

```bash
python3 -m phonelab lock reconcile --device <alias> --reason "verified idle after crash" --json
```

`lock reconcile` recovers retained journals **before** clearing quarantine and preserves owner edits.
If recovery is uncertain or the device is offline, it keeps the journal and quarantine intact and
exits `20` (`WAIT_RESTORE`).
<!-- END:SKILL_WORKFLOWS -->

## 10. Static Hygiene Checks

```bash
python3 tools/check_cleanroom.py
python3 tools/gen_agent_guide.py --check
python3 tools/check_recipes.py
python3 tools/lint_raw_adb.py
```

For CI or stricter script audits, pass `--strict` to `tools/lint_raw_adb.py`. Add inline marker
`phonelab: allow-raw-adb` only for justified exceptions.
