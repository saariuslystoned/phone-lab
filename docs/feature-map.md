# Feature map

One table per roadmap slice. Status: `proven` (device proof on the Pixel 10
Pro Fold exists at the named path), `implemented` (code and tests exist, no
device proof yet or the proof missed its target), `planned`.

## Slice 1 — Live multi-display viewer

| Feature (user-visible) | Modules / endpoints | Automated tests | Device proof | Status |
|---|---|---|---|---|
| List every display with SurfaceFlinger id, logical id, size, state, role (`python3 -m phonelab inventory`) | `phonelab/displays.py`: `parse_surfaceflinger`, `parse_dumpsys_display`, `join`, `inventory`, `to_json`; `phonelab/__main__.py` `inventory` | `tests/test_displays.py` (5 tests on captured `dumpsys` fixtures) | `runs/phone-lab-runs/overnight-20260927/inventory-before-demo.json` | proven |
| Live capture of every non-ignored display with measured fps and capture time, re-discovered every 2 s so Cua displays come and go | `phonelab/capture.py`: `DisplayCapture`, `CaptureManager.rediscover/state/frame/frames` (threads keyed on `uniqueId`) | `tests/test_capture.py` (sf id churn, OFF skip, lookup by sf id / uniqueId / `logical-<n>`) | `runs/phone-lab-runs/overnight-20260927/state-samples-2min-run2-summary.json` (Cua display 1.4–2.0 fps; inner panel 0.25 fps, see Known limits) | proven for the Cua display; implemented for display 0 (below the 0.8 fps target) |
| Viewer page: panels per display, role badges, fps/age footer, OFF placeholder, error text, connection dot, Freeze button | `phonelab/server.py`: `ViewerHandler` `GET /`, `GET /api/state`, `GET /frame/<sf_id|uniqueId|logical-n>.jpg`; `phonelab/ui/index.html` | none (vanilla page) | `runs/phone-lab-runs/overnight-20260927/viewer-run2-page.txt` (page text) and the cockpit's browser inspection | proven |
| Cua panel labelled with session label, package, lease countdown, last action and result; foreign Cua displays show "session unknown" | `phonelab/sessions.py`: `SessionRecord`, `Registry.write/load_all/by_display`; `phonelab/capture.py` `CaptureManager.sessions_now`; `phonelab/cua.py` `demo` writes the record | `tests/test_sessions.py` (4), `tests/test_compose.py::test_unknown_agent_session_still_renders` | `state-samples-2min-run2.jsonl` (`displays[].session` with `lease_remaining_now_ms`, `last_action`) | proven |
| Freeze-frame: labelled composite PNG plus JSON manifest with sha256 per panel, status bar cropped from human panels; last ten manifests listable | `phonelab/server.py`: `compose`, `freeze`, `recent_freezes`; `POST /api/freeze`, `GET /api/freezes` | `tests/test_compose.py` (5: manifest schema, crop, truncation, freeze files, ordering) | `runs/phone-lab-runs/overnight-20260927/freeze-validation.txt` (13/13 checks) and `freeze-proof.{png,json}` | proven |
| `python3 -m phonelab cua demo` drives the synthetic fixture on a Cua display: create, launch, renew every 10 s, tap the counter, retry stale frames, keep the registry current, clean stop | `phonelab/cua.py`: `CuaDriver.call/create/launch/inspect/renew/snapshot/tap/stop`, `fixture_state`, `demo` | `tests/test_cua.py` (7, fake `cua-driver` binary) | `runs/phone-lab-runs/overnight-20260927/demo-run1.log` (85/85 taps `ok`, counter 0→85, clean stop) | proven |
| Serial never appears in UI, logs, manifests, tests | `phonelab/adb.py` `Adb.redact`; every log line and error goes through it | `tests/test_cua.py::test_error_message_is_redacted` | `grep -rn "$(adb get-serialno)"` clean before every commit (recorded in `proof/slice-1-live-viewer/PROOF.md`) | proven |
| Cover panel (OFF) is shown as a placeholder and never captured | `phonelab/capture.py` (`state == "OFF"` → `error "display off"`), `compose` placeholder | `tests/test_capture.py`, `tests/test_compose.py` | `state-samples-2min-run2-summary.json` (Outer Display: OFF, never captured) | proven |

## Slice 2 — Cross-display element refs

| Feature | Modules / endpoints | Automated tests | Device proof | Status |
|---|---|---|---|---|
| Accessibility tree of any display as `GET /api/tree/<logical_id>` (shell-UID UiAutomation under `app_process`, `getWindowsOnAllDisplays`, connected without suppressing the human's services; text and window titles redacted outside the two Cua apps) | `tools/treedump/` (Java, built by `build.sh`), `phonelab/tree.py` `TreeDumper`, `phonelab/server.py` `GET /api/tree/<id>`, `python3 -m phonelab tree <id>` | `tests/test_tree.py` (fake adb speaking the protocol, restart-once), `tests/test_server_tree.py` | `runs/phone-lab-runs/slice-2-20260927/tree-display0-smoke.json` (342 nodes, 0 text leaks, 43–127 ms), `tree-cap*.json` on the Cua display (10–14 ms) | proven |
| Stable short refs per element, overlay in the viewer | `phonelab/refs.py` (`ref_key`, `make_ref`, `assign_refs`, `find`), `phonelab/ui/index.html` refs toggle and chips | `tests/test_refs.py` (11), `tests/test_refs_captured.py` (ref from a captured tree equals the proven one) | `ref-stability.json` and `concurrent-taps*.json`: increment ref `e7f67h` identical across 10 captures plus a toast capture, counter text changing; `viewer-page.txt` | proven |
| Tap by ref on a Cua display while a human types on display 0 | `phonelab/server.py` `POST /api/tap` (agent displays only, registry session, cua-driver snapshot+tap, stale retry) | `tests/test_server_tree.py` (refusals, snapshot then tap at the centre, registry `tap ref`) | `concurrent-taps-run2.json`: 10/10 `ok`, counter +10, 9 of 10 taps during 10.4 s of `input -d 0 text`, typed text intact, human focus kept | proven |
| Transient windows on the agent display (`POST /api/tree/<id>/act` toast, focus, click) | `tools/treedump/` `toast`/`act`, `phonelab/server.py` | `tests/test_server_tree.py` (act focus resolves the node index) | `toast-api-cua-display-run2.png` (toast visible on the Cua display; tree and ref unchanged) | proven |

## Slice 3 — Trails: record and replay

| Feature | Modules / endpoints | Automated tests | Device proof | Status |
|---|---|---|---|---|
| Trail file (`phone-lab.trail.v1`): readable steps with action (`launch`, `tap` by ref, `set_text`, `key`, `swipe`, `wait_for`, `sleep`), display alias, predicate (`fixture_counter`, `text_present`, `ref_present`, `ref_absent`); Cua packages only; refs never coordinates | `phonelab/trails.py` (`Trail`, `Step`, `validate_action`, `validate_predicate`, `load_trail`, `save_trail`, `parse_script`, `derive_predicate`) | `tests/test_trails.py` (round-trip, validation, script grammar, derivation table, non-Cua package refused) | `runs/phone-lab-runs/pixel-10-pro-fold/trails/fixture-five.json` (recorded on the Fold; committed copy `tests/fixtures/trail_fixture_five.json`) | proven |
| `python3 -m phonelab trail record <script>`: execute a plain script live, resolve refs from fresh trees, derive predicates from the fixture oracle (counter before/after), write the trail and a `record` run | `phonelab/replay.py` (`Runner.run_step` with `derive=True`, `record`), `phonelab/__main__.py` `trail record` | `tests/test_replay.py::test_record_derives_predicates` | `runs/phone-lab-runs/pixel-10-pro-fold/fixture-five-record-20260927-092836/` (5/5 ok, predicates 0,1,2,3 + `text_present "Count: 3"`, 78.7 s) | proven |
| `python3 -m phonelab trail replay <trail> --times N`: deterministic replay without an LLM, one Cua session per run, every step re-captures every display before and after, re-resolves the ref, checks its predicate; stop-on-fail marks the rest `skipped` | `phonelab/replay.py` (`Runner`, `replay`), `trail replay` | `tests/test_replay.py` (pass run validated through `phonelab.trace` loaders and sha256; missing ref → fail + skipped; times=3; agent-only; index order) | `fixture-five-replay-20260927-{093015,093343,093453,093605}/` (4/4 pass, 20/20 steps ok, 68.6–72.2 s each with both panels; `fixture-five-replay-20260927-094218/` agent-only 20.8 s); `fixture-wrongref-replay-20260927-093732/` (fail at step 2 `ref zzzzzz not found in tree (5 refs)`, steps 3–4 skipped) | proven; the "tap step ≤ 6 s with both displays" target is missed (13–17 s, inner-panel screencap ≈ 4.2 s each) and met agent-only (4.6–4.8 s) |
| Runs written in the trace format the viewer reads (`run.json` first with `result: null`, rewritten per step; `steps/NNN/step.json`, per-display PNGs with freeze-manifest fields, `phone-lab.tree.v1`); runner owns its registry record (`owner: "phonelab trail"`, `last_action` per step) | `phonelab/replay.py` (`RunWriter`, `capture_all`, `to_tree_doc`) | `tests/test_replay.py` (loaders, sha256, crop) | the six run directories above opened by `python3 -m phonelab trace` (`slice-3-20260927/viewer-observation.txt`) | proven |

## Slice 4 — Trace viewer

| Feature | Modules / endpoints | Automated tests | Device proof | Status |
|---|---|---|---|---|
| Run-directory format that trails write and the viewer reads (`run.json`, `steps/NNN/step.json`, per-display PNGs with freeze-manifest fields, `phone-lab.tree.v1`) | `docs/trace-format.md`; `tests/synth_run.py` generates a conforming run without a device | `tests/test_trace.py` (generator round-trip: sha256 per file, files exist, steps summary) | `runs/phone-lab-runs/pixel-10-pro-fold/fixture-five-replay-20260927-093605/` written by slice 3 and read back by the viewer (`slice-3-20260927/viewer-observation.txt`) | proven |
| Trace page over a run directory: run picker, timeline, per-step before/after screenshots of every display, action, predicate, result, timings bar, lazy element tree with the acted ref highlighted | `phonelab/trace.py` (`list_runs`, `load_run`, `load_step`, `safe_file`, `handle_get`); `phonelab/ui/trace.html`; `GET /trace`, `GET /api/runs`, `GET /api/runs/<run>`, `GET /api/runs/<run>/steps/<n>`, `GET /runs/<run>/<file>` mounted in the live `ViewerHandler` and in the device-free `python3 -m phonelab trace` server (port 8792) | `tests/test_trace.py` (index, loaders, path safety, HTTP routes on port 0) | `slice-3-20260927/viewer-observation.txt`: replay run opened at step 3, both panels' before/after, action, predicate, result, timings bar, tree with `e7f67h` | proven |
| Diff two runs side by side: aligned timeline, per-display screen same/differs from `png_sha256`, action and result equality, duration delta, tree refs added/removed | `phonelab/ui/trace.html` (client-side diff from two `step.json` documents) | none (vanilla page); checked by the cockpit on synthetic runs | `slice-3-20260927/viewer-observation.txt`: replays 093605 vs 093453 at step 3 (inner display same, agent screen differs, action differs on snapshot_id, result same, Δ +1321 ms, +0 −0 refs) | proven |

## Slice 5 — Self-heal

| Feature | Modules / endpoints | Automated tests | Device proof | Status |
|---|---|---|---|---|
| Repair a missing ref from the nearest candidate within a bound (same class and label = moved; same label, other class = class_changed; ties within 10 px are ambiguous), with a `healed` note for the trail | `phonelab/heal.py` (`heal`, `HealResult`, `HealResult.to_json`); integration in `phonelab/replay.py` (`Runner.run_step` heal branch, `action.recorded`, `--max-heal-px`, `--cua-density`); contract in `plans/slice-5-self-heal.md` (`--max-heal-px`, `result.detail.heal`, `trees.heal`; hook is `replay.Runner.run_step`) | `tests/test_heal.py` (`HealTests`: `test_unchanged_tree_needs_no_heal`, `test_moved_60px_heals`, `test_class_changed_heals`, `test_inclusive_bound`, `test_custom_bound`); `tests/test_heal_replay.py` (`HealReplayTests.test_healed`, `test_disabled`, `test_no_recorded_node`) | Fold 2026-09-27: `heal-demo-replay-20260927-165012` at Cua density 380, two taps `healed` (`moved` 40 px, `e7f67h` → `d293z5`), run `pass`, 16.4 s; `proof/slice-5-self-heal/PROOF.md` | proven |
| Anything outside the bound fails loudly with both trees attached (`no_candidate`, `out_of_bound`, `ambiguous`) | `phonelab/heal.py` (`heal` failed notes, `HealResult.evidence`) | `tests/test_heal.py` (`test_out_of_bound_fails`, `test_deleted_node_no_candidate`, `test_ambiguous_fails`, `test_trees_unchanged`); `tests/test_heal_replay.py` (`test_out_of_bound`) | Fold 2026-09-27: `heal-demo-replay-20260927-165031` at density 640, step 1 `fail` `out_of_bound` 340 px > 120, `trees.heal` recorded + current written, run `fail`; badge and heal note read in the trace viewer | proven |

## Slice 6 — Numbered tap targets ("marks")

| Feature | Modules / endpoints | Automated tests | Device proof | Status |
|---|---|---|---|---|
| `python3 -m phonelab marks <id>` numbers the tap targets of one display (actionable or labelled nodes with a ref, full-window containers skipped, focused app window only unless `--include-system`, rows top-to-bottom then left-to-right with a 24 px tolerance), writes an overlay PNG with numbered boxes (status bar cropped) and prints the marks JSON; `python3 -m phonelab tap <id> '#N'|<ref> [--expect-ref REF]` re-reads the tree, refuses a stale number or a non-Cua package (exit 3), taps with `input -d` | `phonelab/marks.py` (`select`, `order`, `resolve`, `render`, `windows_for`); `phonelab/__main__.py` (`run_marks`, `run_tap`, `marks`, `tap`); spec `plans/slice-6-marks.md` | `tests/test_marks.py` (filter, ordering stability, resolve, render size/crop, CLI parsing, fake-adb `run_marks`/`run_tap` incl. stale and package refusals) | Fold 2026-10-06, inner panel: `marks 0` twice → identical numbering (INCREMENT = #2, `b4cmbt`), 1.0–1.1 s (screencap 0.9–1.0 s); 3× `tap 0 '#2' --expect-ref b4cmbt` → Count 0→3, 241–311 ms each; wrong `--expect-ref` → exit 3, no tap; `proof/slice-6-marks/PROOF.md` | proven |

## Any-app trails (2026-09-29)

Proven on the Fold with OpenClaw's Android debug build in its synthetic
screenshot-fixture mode (no Gateway, no personal data); packet
`proof/any-app-openclaw-20260929/PROOF.md`.

| Feature | Modules / endpoints | Automated tests | Device proof | Status |
|---|---|---|---|---|
| Any package in trails (Android package-name check replaces the fixture allow-list); `record` allows only the packages the script launches | `phonelab/trails.py` (`PACKAGE_RE`), `phonelab/replay.py` `record` | `tests/test_trails.py::test_any_app_package_validation` | `runs/phone-lab-runs/openclaw-pr-proof-20260929/trails/oc-143466-resize.json`, `oc-155918-jump.json` | proven |
| `--app PKG` on `tree`, `serve`, `trail record`, `trail replay` adds tree text and act access for that app | `phonelab/__main__.py`, `phonelab/server.py`, `phonelab/replay.py` (`AdbBackend.add_apps`) | `tests/test_replay.py::test_backend_add_apps_and_cli_app` | same trails (labels resolved from OpenClaw text) | proven |
| `launch` with activity and intent extras through `am start -W --display <agent display>`; taps then go through `input -d` because Cua owns no task | `phonelab/trails.py`, `phonelab/replay.py` `Runner.run_step` | `test_launch_with_activity_and_extras`, `test_launch_with_extras_and_input_tap` | `runs/phone-lab-runs/openclaw-pr-proof-20260929/phonelab-runs/pixel-10-pro-fold/oc-155918-jump-*` (step 6 `via: input`) | proven |
| `resize` action (`wm size`/`wm density -d`) on the agent display, reset on close | `phonelab/replay.py` `Runner.run_step`, `close_session` | `test_resize_action_and_script`, `test_resize_action_and_cleanup` | `runs/phone-lab-runs/openclaw-pr-proof-20260929/phonelab-runs/pixel-10-pro-fold/oc-143466-resize-replay-*` (nine live resizes, same task) | proven |
| `tap label:"…"` / `set_text label:"…"` resolved at record time to one clickable or editable ancestor | `phonelab/refs.py` `resolve_label`, `phonelab/replay.py` | `test_tap_and_set_text_label_script`, `test_record_resolves_tap_label_and_replay_uses_ref` | both trails | proven |
| A label step whose ref is gone re-resolves by label before the geometric heal (the geometric heal needs the node's own label; a Compose text field's label is a child) | `phonelab/replay.py` `Runner.run_step` | `test_label_step_re_resolves_when_ref_is_gone` | `oc-143466` head replay step 3, `oc-155918` head replay step 6 (`healed`, reason `label`) | proven |
| Record-mode tap/launch predicates come from the fixture oracle only when the session app is the fixture | `phonelab/replay.py` `Runner._fixture_oracle` | `test_record_other_app_derives_no_fixture_predicates` | `oc-155918-jump` record (first attempt failed "counter stayed at 0") | proven |
| treedump clears the UiAutomation node cache before every tree read | `tools/treedump/.../Main.java` `handleTree` | none (device behaviour) | `runs/phone-lab-runs/openclaw-pr-proof-20260929/events.jsonl` `stale-tree`: old jar missed a reopened drawer that `uiautomator dump` saw; new jar sees it | proven |
| `TreeDumper.tree()` restart pushes the jar and retries the connect | `phonelab/tree.py` | `tests/test_tree.py::test_restart_without_start_pushes_the_jar` | `runs/phone-lab-runs/openclaw-pr-proof-20260929/events.jsonl` `no-push-on-restart`, `foreign-uiautomator` | proven |

## Canonical agent skill

| Feature | Modules / docs | Automated tests | Proof | Status |
|---|---|---|---|---|
| Canonical progressive-disclosure skill ([`skills/phone-lab/SKILL.md`](../skills/phone-lab/SKILL.md)), four generated references (`commands.md`, `workflows.md`, `sessions-handoffs.md`, `evidence-benchmarks.md`), byte-identical safety contract in `SKILL.md` and `AGENTS.md`, and standalone install guide ([`docs/skill-install.md`](skill-install.md)) | `tools/gen_agent_guide.py`, `tools/check_skill.py`, [`workflow-recipes.md`](workflow-recipes.md), [`session-journals.md`](session-journals.md), [`benchmark-recipe.md`](benchmark-recipe.md) | `tests/test_check_skill.py`, `tests/test_d7_tools.py` | — (2-harness behavioral routing run pending pre-merge) | implemented |
| Machine-readable operation recipes (roles, artifacts, failure policies, helper dispositions, bypass triggers) and the proof manifest schema with enforced expiry | [`recipes/`](recipes/README.md), `tools/check_recipes.py`, `tools/gen_agent_guide.py` | `tests/test_recipes.py` | — (dispositions provisional pending helper replay) | implemented |

## Retired skills

Removed from `main` after pre-prune commit
`e822e5155d2dc0542bd4e9315c8fd0ce8fc1744a`; git history is the archive.

- **Slice 1 viewer acceptance loop** (`skills/phone-lab-verify/`, including
  `scripts/verify.py` and `tests/test_verify_runs_dir.py`) — retired.
- **XML journey compiler and results formatter** (`skills/phone-lab-journey/`,
  including `scripts/journey_to_script.py`, `scripts/journey_results.py`,
  examples, and `tests/test_journey_skill.py`) — retired. `phonelab/trails.py`
  verbatim `name` line support remains in place (covered by
  `tests/test_trails.py::test_name_line_keeps_sentence_verbatim` and
  `tests/test_replay.py::test_journey_sentence_names_carry_into_record_and_replay_runs`).
- **Vendored Compose adaptive skill** (`skills/adaptive/`, Apache-2.0) —
  removed.

## Shared machine (2026-09-27, proven with two phones)

| Feature | Code | Tests | Proof | Status |
|---|---|---|---|---|
| Two phone-lab instances on one machine: busy port fails fast, `--port 0` picks a free one, runs and the session registry live under `runs/phone-lab-runs/<device-tag>/`, a second viewer for the same device is reported in the banner and in `/api/state.viewers`, a bare command with two phones stops and names models only | `phonelab/server.py` (`PortInUse`, `bind_viewer`, `viewer_url`), `phonelab/presence.py`, `phonelab/sessions.py` (`Registry(runs_root, device_tag)`), `phonelab/adb.py` `device_tag` | `tests/test_server_port.py` (3), `tests/test_presence.py` (7), `tests/test_sessions.py`, `tests/test_adb.py` | `proof/shared-machine-instances/PROOF.md` "Two-phone proof" sections; raw `runs/phone-lab-runs/pixel-10-pro-xl/followups-20260927/` (XL on 60877, Fold on 61134, second XL viewer on 60909 listed in `viewers`, freezes in each device dir, bare `inventory` exit 2) | proven |
| Publishable freeze: `POST /api/freeze?panels=agent` composes agent panels only, manifest `panels_included` | `phonelab/server.py` `compose`, `freeze`, `/api/freeze` | `tests/test_compose.py` (agent-only compose, freeze stem, HTTP 200/400) | `runs/phone-lab-runs/pixel-10-pro-xl/followups-20260927/agent-only-freeze.txt` (synthetic run) and `xl-agent-freeze-device.txt` (real XL: agent-only freeze with no agent display gives an empty canvas and `panels: []`, `panels=bogus` gives 400); no Cua display was live on the Fold during the run; publishing steps in `docs/publishing-proof-images.md` | proven (`runs/phone-lab-runs/pixel-10-pro-xl/20260927/freeze-agent-164823.{png,json}` from a live Cua display on the XL, 1 agent panel, see `xl-agent-freeze-live.txt`) |

## Tier 1 & Tier 2 — Visual proof, zero-a11y driving, and driver staging

| Tier / Item | Feature | Modules / endpoints | Automated tests | Device proof | Status |
|---|---|---|---|---|---|
| Tier 1 #1 | Unified device resolver (`--device` codename/product/model/tag), USB-over-Wi-Fi deduplication, wireless `connect`, duplicate-model `device_tag` disambiguation, `ADB_TCP_SERIAL_RE` redaction, and cooperative exclusive device locks with live busy-process guard | `phonelab/adb.py`, `phonelab/devices.py`, `phonelab/lock.py`, `phonelab/__main__.py` | `tests/test_adb.py`, `tests/test_devices.py`, `tests/test_lock.py` | — | implemented |
| Tier 1 #2 | Unrooted device vitals (`dumpsys battery`, `thermalservice`, `gfxinfo`, `SurfaceFlinger --latency`, GPU devfreq), `--wait-cool` / `--require-unplugged` / `--taskset` / brightness guard, JSONL logging, and `run.json` hooks | `phonelab/vitals.py`, `phonelab/replay.py`, `phonelab/__main__.py` | `tests/test_vitals.py` | — | implemented |
| Tier 1 #3 | Foldable posture awareness (`detect_posture`, `resolve_display` handling OFF cover/inner panels), verified still `capture` (`strip_png_prefix`, non-black luma/color validation, burst, status-bar crop), verified MP4 `record` (`screenrecord`, `ffprobe`, keyframe extraction, `/data/local/tmp/` cleanup), and offline phase-matched `ssim` (Wang et al. luminance SSIM, shift alignment, normalized/pixel crop, directory pairing, exit 4 below `--min-ssim`) | `phonelab/displays.py`, `phonelab/capture.py`, `phonelab/record.py`, `phonelab/ssim.py`, `phonelab/__main__.py` | `tests/test_displays.py`, `tests/test_capture_proof.py`, `tests/test_record.py`, `tests/test_ssim.py` | — | implemented |
| Tier 1 #4 | Zero-a11y driving & `uiautomator` fallback: delimiter-safe `uiautomator` XML parser (ET + dual-quote regex fallback, zero-width char stripping) wired as auto-fallback into `tree`/`marks`/`tap` (`--fallback-uiautomator`/`--no-fallback`); `tap --xy`/`--pct`, `drag`, `swipe`, `key`, `launch` with `am start` error diagnostics, `dismiss-modals` (16 KiB ELF, legacy SDK, ANR), plus trail `drag` & `xy`/`pct` support | `phonelab/uiautomator.py`, `phonelab/driving.py`, `phonelab/trails.py`, `phonelab/replay.py` (`Runner.run_step`), `phonelab/__main__.py` | `tests/test_uiautomator.py`, `tests/test_driving.py`, `tests/test_trails.py` | — | implemented |
| Tier 1 #5 | Packaging entrypoint (`pyproject.toml` -> `phonelab`) and standardized `--json` CLI scripting across subcommands | `pyproject.toml`, `phonelab/__main__.py`, `README.md`, `docs/feature-map.md` | `tests/test_cli_json.py` | — | implemented |
| Tier 2 #6 | Pre/post-run fault snapshots (`logcat`, `dropbox`, `boot_id` + `/dev/kmsg`/`dmesg` cursor delta, `/proc/pvr/gpu00/debug_dump`) and preflight stuck-GPU wedge detector (`faults check-gpu` / `wrap`) | `phonelab/faults.py`, `phonelab/replay.py`, `phonelab/__main__.py` | `tests/test_faults.py` | — | implemented |
| Tier 2 #7 | Driver staging & runtime verification: pure-Python ELF32/ELF64 16 KiB `PT_LOAD` alignment checker, Zip-Slip-safe `.apk`/`.adpkg.zip` `.so` scanner, `verify-apk`, `stage-driver` (`/sdcard/Download/` or `run-as` container with `/data/local/tmp/` cleanup), and `check-maps` (`/proc/<pid>/maps` fallback chain + SwiftShader/pastel/vendor Vulkan detection) | `phonelab/staging.py`, `phonelab/__main__.py` | `tests/test_staging.py` | — | implemented |
| — | Bounded lab-only device commands: `exec` under a held lease with device-side `timeout -k`, host process-group deadline, side-channel liveness probes, stall limit, lease renewal, session-wide remote cleanup (survives repeated signals and a lost connection), fault snapshot, and opt-in `--recover-reboot` | `phonelab/exec_cmd.py`, `phonelab/registry.py`, `phonelab/__main__.py` | `tests/test_exec.py` | — | implemented |
| — | Lab-only file copy to the device: `push` through the gates and the watchdog of `exec`, limited to `/data/local/tmp/` and `/sdcard/Download/` (symlinks refused), with an SHA-256 check before the target is replaced | `phonelab/push_cmd.py`, `phonelab/exec_cmd.py`, `phonelab/registry.py`, `phonelab/__main__.py` | `tests/test_push.py` | — | implemented |

## How to read this

A row is `proven` only when the named proof path exists under
`runs/phone-lab-runs/` (git-ignored, local) or `proof/` (tracked, text
only) and the tracked proof packet cites it. `implemented` rows have code
and passing tests but either no device run yet or a run that missed its
numeric target; the target and the measured number are in the proof
packet. Planned rows name the modules a slice will most likely touch so
that reviewers can see where new code should land.

## Known limits

- **Any-app limits (2026-09-29).** `screenrecord` records physical displays
  only, so sub-second transitions on an agent display need a physical
  display (OpenClaw's drawer timing was filmed on display 0). The
  `phone-lab.tree.v1` trace tree drops `scrollable` and `editable`.
  Android allows one UiAutomation client: another tool's `uiautomator dump`
  on the same phone makes treedump reconnect (retried, not prevented).
  Oracles exist only for the Cua fixture; other apps need explicit
  `expect`/`wait_for` predicates.

- **1–2 fps ceiling, and lower on busy human screens.** Capture is one
  `adb exec-out screencap -p` per frame. The Cua display (1080x1920, flat
  UI) captures in 0.3–0.8 s. The inner panel (2076x2152) captured in 0.9 s
  on flat content when ADR 001 was written, but 3–4 s on the wallpaper home
  screen (a 4 MB PNG; raw and gzip transports measured 1.9–3.3 s over a
  12 MB/s adb link). The viewer shows the measured rate per panel instead
  of pretending otherwise. Opt-in alternative measured on the Pixel 10 Pro
  XL (`docs/spike-display0-streaming.md`): `serve --stream-human` streams
  logical display 0 with `screenrecord` h264 through ffmpeg at up to
  `--stream-max-fps` (default 5), ≈ 0.35 s latency, frames downscaled to
  `--max-height`; needs ffmpeg on PATH; proven beside a Cua session on the Fold (posture change untested; first frame after idle ≈ 5 s; streamed freezes report the decoded size).
- **No session list in Cua.** phone-lab only knows sessions that were
  created through it (the on-disk registry). Any other Cua display shows
  "session unknown to phone-lab".
- **Display-0 privacy.** Display 0 is the human's screen. Frames and
  freezes stay under git-ignored `runs/`; composites crop the status bar;
  nothing from display 0 is committed or published.
- **Cua surface swaps.** Every Cua snapshot gives the agent display a new
  SurfaceFlinger id (uniqueId and logical id stay). Capture threads follow
  uniqueId, so one transient "screencap returned no PNG" per snapshot is
  expected and the sequence continues.
- **Toast windows are invisible to the tree.** A toast is drawn on the
  display but is not an accessibility window, so `/api/tree` lists the
  same windows during a toast; the proof shows it with a screencap.
- **Demo owns its registry record.** `POST /api/tap` writes `last_action =
  tap ref`, but a running `cua demo` rewrites the record every 2 s from its
  own copy, so the viewer strip shows the demo's last action again within
  2 s. Slice 3's runner owns its own session and record instead.
- **One Cua session per replay run.** After `am force-stop` a second `app
  launch` in the same Cua session is refused with `owned_task_missing`, so
  `trail replay --times N` creates and stops one session per run (≈ 1.5 s).
- **Replay speed is capture-bound.** With both panels captured a five-step
  run takes ≈ 70 s on the Fold (inner-panel screencap ≈ 4.2 s, twice per
  step); `--agent-only` brings it to ≈ 21 s. The cost is the device-side PNG and
  its transfer (slice 1 measured it transport-bound), so host-side
  downscaling would not help; the levers are capturing human panels only
  after each step, making agent-only the default, or a streaming capture.
- **Fold posture moves logical ids.** Logical 0 is the active panel (inner
  when open, cover when closed; the other is OFF under id 3 or 1). Trees
  and refs are per logical id, so a posture change is a new display.
- **Shared machine.** Emulators (`emulator-*` serials) are ignored unless
  selected with `--serial` or allowed with `--allow-emulators`; with several
  phones attached, pick one with `--serial`, `--model`, or `ANDROID_SERIAL`.
  A busy port fails fast (`--port 0` picks a free one); runs and the
  session registry live under `runs/phone-lab-runs/<device-tag>/`, where the
  tag is derived from the model name; a second viewer for the same device
  is reported (banner, `/api/state.viewers`), not refused. Still open: two
  phones of the same model share a tag unless one passes `--device-tag`;
  legacy untagged records in the flat `sessions/` directory are read by
  every device's viewer; presence is advisory, so two viewers that both
  freeze still write into the same day directory (names never collide).
  Spec: `plans/shared-machine-instances.md`.
