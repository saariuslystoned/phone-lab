# phone-lab

A personal, open-source lab for experimenting with Android phones and the agents that drive them.

Built from scratch around a few needs that existing tools don't cover:

- **See every display at once.** The human's screen and every agent display (for example
  [Cua](https://github.com/trycua/cua)'s private virtual displays) side by side, live, labelled.
- **Element references.** Stable references to on-screen elements on *any* display, not just display 0.
- **Trails.** Record a session as readable steps plus recorded actions, and replay it deterministically.
- **A trace viewer.** Per-step screenshots, element trees, and results for every run.
- **Self-heal.** Replays that notice small drift and repair it, failing loudly otherwise.

Foldables and multi-display devices are first-class. Proof is part of the product: every run
produces evidence a human and an agent can both check.

## Status

Slice 1 (live multi-display viewer) is a working prototype, proven on a
Pixel 10 Pro Fold with a live Cua session: display 0, the (off) cover panel
and the Cua agent display side by side with measured fps per panel, the Cua
panel labelled with session label, package, lease and last tap result, and a
freeze-frame button that writes a labelled composite plus a JSON manifest.
Display 0 runs well under 1 fps on busy screens; see the known limits in
[docs/feature-map.md](docs/feature-map.md).

Slice 2 (cross-display element refs) is proven on the same phone: a small
Java program under `app_process` reads the accessibility tree of any
display, `GET /api/tree/<logical_id>` serves it with short content-stable
refs, the viewer overlays the refs, and `POST /api/tap` taps a ref on a Cua
display through cua-driver. The fixture's increment ref stayed identical
across ten captures and a toast, and ten tap-by-ref calls landed while a
synthetic human typed on display 0 (`proof/slice-2-element-refs/PROOF.md`).

Run it (Python 3.12 plus Pillow, one authorized device on USB):

```bash
python3 -m unittest discover -s tests -v
python3 -m phonelab inventory
python3 -m phonelab serve                      # http://127.0.0.1:8791/
python3 -m phonelab serve --port 0             # a free port; the URL is printed
python3 -m phonelab cua demo --driver /path/to/cua-driver --duration 300 --tap-every 8
sh tools/treedump/build.sh                      # needs the Android SDK (javac, d8)
python3 -m phonelab tree 0                      # element tree of logical display 0, with refs
python3 -m phonelab tree 0 --app com.example.app # include specific third-party app in tree dump
python3 -m phonelab marks 0                     # numbered tap targets: overlay PNG + JSON ("tap 3")
python3 -m phonelab tap 0 '#3' --expect-ref e7f67h  # tap mark 3; refuses if it is no longer that ref
python3 -m phonelab tap --pct 0.5,0.45              # zero-a11y normalized tap on the active display
python3 -m phonelab drag --from-pct 0.5,0.8 --to-pct 0.5,0.2
python3 -m phonelab swipe 540 1500 540 400 --display active
python3 -m phonelab key KEYCODE_BACK --display active
python3 -m phonelab launch com.example.app --activity .MainActivity --fresh
python3 -m phonelab dismiss-modals                  # dismiss 16 KiB / legacy SDK / ANR dialogs
python3 -m phonelab tree 0 --fallback-uiautomator   # dump via uiautomator XML when treedump.jar is absent
python3 -m phonelab capture --display active --assert-nonblack --json
python3 -m phonelab record --duration 15 --display active --json
python3 -m phonelab ssim ref.png cand.png --min-ssim 0.95 --json
python3 -m phonelab stage-driver libdriver.so --dest run-as --package com.example.debug
python3 -m phonelab check-maps com.example.debug libdriver.so
python3 -m phonelab verify-apk com.example.debug --expected-sha256 <hex>
python3 -m phonelab serve --driver /path/to/cua-driver --app com.example.app
python3 -m phonelab trail record my_script.txt --name my-trail --app com.example.app
python3 -m phonelab trail replay my-trail.json --app com.example.app
```

To drive a busy UI app, acquire a lock **before launching**, then pass the same
`--owner` (alias `--lock-owner`) to `tap`, `double-tap`, `drag`, `swipe`, `key`,
`dismiss-modals`, or `force-stop`. An owner name without a live lease does not
bypass the busy check. For every other guarded command, the lease holder is
blocked by active UI apps but not by idle background ones. Compute jobs always
block.

A CLI lock tracks no process by default, so it outlives the shell that took it
and ends on `release` or when `--ttl` expires (default 1800 s). Expiry
quarantines the device, so run `lock renew` during long work. Pass `--pid` to
quarantine as soon as a specific process dies. If another owner holds the
device, `--wait-timeout S` waits up to `S` seconds for the release.

```bash
phonelab lock acquire --owner ui-session --ttl 900 --wait-timeout 60
phonelab stage-driver driver.zip --expected-sha256 "$SHA256" --owner ui-session
phonelab launch com.example.app --owner ui-session
phonelab double-tap 120 240 --interval-ms 80 --owner ui-session
phonelab key KEYCODE_A --hold-ms 750 --owner ui-session
phonelab force-stop com.example.app --owner ui-session
phonelab pull /sdcard/Download/result.txt ./result.txt --owner ui-session --json
phonelab rm-staged /sdcard/Download/driver.zip --expected-sha256 "$SHA256" --owner ui-session
phonelab lock release --owner ui-session
```

- Double taps default to an 80 ms device-side delay. Timed keys require
  `input help` to advertise `keyevent --duration` (no root); unsupported
  devices fail rather than substitute a fixed long press. `force-stop` checks
  `ps` for remaining package and `:service` processes.
- Set `SHA256` to the trusted 64-hex digest. `stage-driver --expected-sha256`
  (alias `--verified-sha256`) checks before push and again at the destination.
  A pin cannot be combined with `--no-verify-sha256`.
- `pull` replaces the local file on success and reports `bytes` and `sha256`.
  `push` does the same in the other direction, on lab devices only (see below).
  `rm-staged` accepts only a single literal filename under `/sdcard/Download/`;
  use its optional digest check to avoid removing a different version.

### Visual proof, zero-a11y driving, and driver staging (Tier 1 & Tier 2)

- **Foldable posture & visual proof (Tier 1 #3):** `phonelab capture` strips multi-display PNG prefixes, rejects black/blank frames (`--assert-nonblack`), supports bursts, and resolves foldable cover/inner/active displays (`detect_posture`, `resolve_display`). `phonelab record` records MP4 clips via `screenrecord`, verifies streams with `ffprobe`, extracts a keyframe PNG, and cleans device temp files. `phonelab ssim` compares still PNGs or directories offline with Wang et al. luminance SSIM, shift alignment, and optional crops.
- **Zero-a11y driving & `uiautomator` fallback (Tier 1 #4):** `tree`, `marks`, and `tap` automatically fall back to `uiautomator dump` XML (`--fallback-uiautomator` / `--no-fallback`) with a delimiter-safe parser and zero-width character stripping. Direct coordinate driving (`tap --xy`/`--pct`, `drag`, `swipe`, `key`, `launch` with `am start` error diagnostics, `dismiss-modals`, and `drag`/`xy`/`pct` trail steps) drives apps without an accessibility tree.
- **Driver staging & verification (Tier 2 #7):** `phonelab stage-driver` verifies pure-Python ELF32/ELF64 16 KiB `PT_LOAD` alignment (with Zip-Slip-safe `.apk`/`.adpkg.zip` `.so` scanning) and SHA-256 digests when staging to `/sdcard/Download/` or a debuggable `run-as` container. `phonelab check-maps` inspects `/proc/<pid>/maps` (`run-as` -> `shell` -> `su -c`) and flags SwiftShader/pastel/stock vendor Vulkan fallbacks; `phonelab verify-apk` checks `pm path` + `sha256sum`.
- **Packaging, resolver, dedupe & locks (Tier 1 #1, #5):** Installable via `pip install -e .` / `pipx install .` (`phonelab` console script + `python3 -m phonelab`), standardized `--json` output, friendly device aliases (`--device lab-alpha`), USB-over-Wi-Fi deduplication, `phonelab connect`, and cooperative exclusive device locking (`phonelab lock`) with live busy-process checks.
- **Unrooted vitals & fault forensics (Tier 1 #2, Tier 2 #6):** `phonelab vitals` and `phonelab bench` collect battery/power (mW/mJ), HAL thermal zones, `SurfaceFlinger --latency`, `gfxinfo framestats`, and GPU devfreq with `--wait-cool`, `--require-unplugged`, `--taskset`, and brightness save/restore; `phonelab faults` captures before/after `logcat`/`dropbox`/kernel/PVR deltas and preflight stuck-GPU checks.
- **Bounded device commands:** `phonelab exec --lock-owner <owner> -- <cmd>` runs a device shell command on a `role: "lab"` device under a lease you hold, with device-side and host-side timeouts and a liveness watchdog that reports a wedged device in about 35 s. Personal and unlisted devices are refused with exit `3` before the command starts. A run that times out or is interrupted leaves no process behind on the device. `phonelab push <file> /data/local/tmp/ --lock-owner <owner>` copies a file through the same gates and replaces the target only after its SHA-256 matched. Exit codes and flags: [docs/workflow-recipes.md](docs/workflow-recipes.md).

Other agents' emulators, phones, and phone-lab instances can share the
machine: phone-lab never picks an `emulator-*` device on its own, and with
several phones attached it asks you to choose with `--serial S`,
`--model "Pixel 10 Pro Fold"`, or `ANDROID_SERIAL`. Errors name models,
never serials. A busy port fails fast and names the port; `--port 0` picks
a free one. Everything an instance writes goes under
`runs/phone-lab-runs/<device-tag>/` (the tag comes from the model name,
for example `pixel-10-pro-fold`; override with `--device-tag`), so
sessions and freezes of different phones never mix. A second viewer for
the same device is reported in the banner and in `/api/state.viewers`,
not refused. See [plans/shared-machine-instances.md](plans/shared-machine-instances.md).

- [skills/phone-lab/SKILL.md](skills/phone-lab/SKILL.md) — canonical progressive-disclosure agent skill
- [docs/skill-install.md](docs/skill-install.md) — standalone skill installation and trusted runtime provisioning
- [docs/workflow-recipes.md](docs/workflow-recipes.md) — authoritative workflow recipes and safety contract
- [docs/recipes/](docs/recipes/README.md) — machine-readable operation recipes and the proof manifest schema
- [docs/benchmark-recipe.md](docs/benchmark-recipe.md) — ABBA/BAAB paired benchmarks and session receipts
- [docs/adr-001-tech-stack.md](docs/adr-001-tech-stack.md) — the stack decision
- [docs/feature-map.md](docs/feature-map.md) — features, modules, tests, proof, status
- [docs/session-journals.md](docs/session-journals.md) — durable session journals, personal-role recovery, and exit-20 owner handoffs
- [plans/roadmap.md](plans/roadmap.md) — slices 1–5

## Lab-only provisioning

[Pool roles, guarded fastboot and offline init_boot overlays](docs/provisioning.md)
are opt-in. Unlisted devices and entries without `role: "lab"` cannot use the
new device commands. Use `--dry-run` to check a plan without contacting USB.

## License

MIT
