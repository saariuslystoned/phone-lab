# Agent Contract

`phone-lab` is a public MIT Android device-lab CLI and multi-display harness.
Protect attached devices, owner privacy, and clean-room boundaries.

## Authority and scope

- One bounded slice per branch and worktree; review before merge; **workers
  never self-merge**.
- Default NO to added CLI, flag, or config surface unless scoped;
  [`phonelab/registry.py`](phonelab/registry.py) is the single command catalog
  and `--describe` parity must stay at `0` drift.
- Default device role is **`personal`** (fail-closed); destructive operations,
  provisioning, fastboot, and arbitrary `lock run` child commands are
  **`lab`-role only** ([provisioning](docs/provisioning.md)).
- Commit author:
  `Bobby Bones <159389674+saariuslystoned@users.noreply.github.com>`.

## Ownership and device coordination

- Single authoritative execution host per physical device
  ([`phonelab/lock.py`](phonelab/lock.py)): shared per-device kernel lock
  (`fcntl.flock`), private `0o600` credentials, and monotonic generations across
  CLI, legacy lock, and SSH callers. Do not bypass active leases with unscoped
  raw `adb`.
- Require an explicit selector (`--serial`, `--model`, or local pool alias) when
  multiple devices are attached; never implicitly select `emulator-*`. Reject
  ambiguous selectors, conflicting authorities, foreign ADB servers, and
  network-filesystem lock roots.
- Prefer `python3 -m phonelab lock run` for bounded-wait, heartbeat-renewed,
  quiescence-verified runs; persistent leases (`lock acquire`/`renew`/`release`)
  share the same authority. `lock status` reports contention and quarantine as
  data.
- Serialize UiAutomation access even within a lease
  ([`phonelab/uiautomator.py`](phonelab/uiautomator.py)). Unresolved workloads
  or expired heartbeats quarantine the device rather than assuming safety.

## Surfaces and required reading

| Surface | Contract | Keep here |
| --- | --- | --- |
| CLI & Discovery | [`phonelab/registry.py`](phonelab/registry.py), [`phonelab/__main__.py`](phonelab/__main__.py) | `python3 -m phonelab --describe`; order-independent globals (`--serial`/`--model`/`--json`); structured diagnostics; `0` parity drift. |
| Locking & Pool | [`phonelab/lock.py`](phonelab/lock.py), [`phonelab/devices.py`](phonelab/devices.py) | Single-host `flock` authority, `lock run`, auto short leases, `0o600` tokens, process-group quiescence, quarantine; keep pool config local (`~/.config/phonelab/pool.json`). |
| Sessions & Handoffs | [`phonelab/journal.py`](phonelab/journal.py), [`phonelab/handoff.py`](phonelab/handoff.py), [`docs/session-journals.md`](docs/session-journals.md) | Durable `0o600` session journals, owner-edit protection, `personal`-role default, and structured exit-`20` owner handoffs (`WAIT_UNLOCK`, `WAIT_AUTH`, `WAIT_USB_REPLUG`, `WAIT_RSA`, `WAIT_SETUP_WIZARD`, `WAIT_RESTORE`). |
| Receipts & Evidence | [`phonelab/evidence.py`](phonelab/evidence.py), [`phonelab/receipts.py`](phonelab/receipts.py), [`phonelab/extension_boundary.py`](phonelab/extension_boundary.py), [`docs/benchmark-recipe.md`](docs/benchmark-recipe.md), [`docs/extension-boundary.md`](docs/extension-boundary.md) | Non-root `check-maps --evidence` separates `claim`, `verdict`, and `evidence_tier`; versioned receipts keep raw artifacts private; ABBA/BAAB evaluator requires `>= 2` valid blocks; schema-only extension boundary (no plugin runtime). |
| Displays & UI | [`phonelab/displays.py`](phonelab/displays.py), [`docs/feature-map.md`](docs/feature-map.md) | Logical display `0` tracks the active panel; re-run `python3 -m phonelab inventory` after posture changes; join SurfaceFlinger (`screencap -d`) and logical (`input -d`) IDs on `uniqueId`. |
| Provisioning | [`docs/provisioning.md`](docs/provisioning.md), [`phonelab/provisioning.py`](phonelab/provisioning.py) | `fastboot` and `provision-android` require explicit `--serial` and `role: "lab"`; single operation only; never bypass security settings, Play Protect, or PIN keyguards. |
| Proof Media | [`docs/publishing-proof-images.md`](docs/publishing-proof-images.md) | `runs/` and PNGs are git-ignored; personal screens stay local; sanitized agent-only composites publish via `saari-co/public-oss-proof-assets` (owner-gated). |
| Hygiene & CI | [`REPO_HYGIENE.md`](REPO_HYGIENE.md), [`.github/workflows/ci.yml`](.github/workflows/ci.yml), [`tools/check_cleanroom.py`](tools/check_cleanroom.py) | Run `python3 tools/check_cleanroom.py` and `python3 -m unittest discover -s tests` before push; root stays front-door files only. |

## Proof, verification, and human gates

- Non-trivial claims need command output, test results, manifests, or capture
  paths. Long runs keep `STATE.md`, `events.jsonl`, `heartbeat`, and `PROOF.md`
  under `runs/phone-lab-runs/<device-tag>/` (model tag, never serial; use
  `--port 0` when `8791` may be occupied).
- **Human approval is required** for merges, publishing proof images,
  destructive lab wipes (`--allow-lab-userdata-wipe`), personal-device
  mutations, and security/account changes. Never change security settings,
  bypass Play Protect, or dismiss a PIN keyguard (a swipe-only keyguard may be
  swiped).

## Public clean-room boundary (fail-closed)

- Never print, log, commit, or publish real device serials, IMEIs, MACs,
  non-test LAN `IP:port` endpoints, alias-to-serial maps, `/proc/<pid>/maps`
  dumps, local user home paths, vendor binaries/blobs, proprietary game
  packages/captures, or private repository references.
- Design ideas come from public write-ups; never copy or cite private
  repositories into this MIT repo.
