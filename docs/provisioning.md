# Lab-only provisioning

Keep the registry local (`--pool-config`, then `PHONELAB_POOL_CONFIG`, then
`~/.config/phonelab/pool.json`). Example with placeholders:

```json
{"devices": [
  {"alias": "lab-alpha", "role": "lab", "os_role": "android", "preferred_slot": "a",
   "adb_serial": "<adb-serial>", "fastboot_serial": "<fastboot-serial>"},
  {"alias": "personal-handset", "serial": "<personal-serial>"}
]}
```

`fastboot` and `provision-android` require an explicit, unique `--serial` and
`role: "lab"`. The default is `personal`. A transport-specific serial takes
precedence over the legacy `serial`. `os_role` (`android` or `linux`) is
metadata; only `preferred_slot` (`a` or `b`) pins slot changes. Neither
command uses device discovery, model selection or `ANDROID_SERIAL`.

```sh
phonelab fastboot --serial '<fastboot-serial>' --dry-run --json -- getvar current-slot
phonelab provision-android --serial '<adb-serial>' --dry-run --json
```

Pass wrapper flags before `--`. Fastboot accepts one operation: `getvar`,
`reboot`, `reboot-bootloader`, `continue`, `flash PARTITION FILE`, `erase`,
`format`, `-w`, `set_active SLOT` or `--set-active=SLOT`. Extra options and
chained commands are rejected. `-w` and writes to userdata or metadata need
`--allow-lab-userdata-wipe`; switching away from the pin needs
`--allow-role-override`. Neither flag changes device authorization. Receipts
omit raw tool output and serials. A dry run does not check the live device.

Provisioning requires an already authenticated ADB connection and
`ro.adb.secure=1`. It marks setup complete, removes the ADB authorization
timeout, requests wakefulness on AC/USB, attempts to disable Setup Wizard
and sends HOME. Only the wizard step is optional.

## Unsigned v4 images

```sh
phonelab patch-init-boot --input init_boot.img --inspect --json
phonelab patch-init-boot --input init_boot.img --output patched.img --adb-pubkey lab.pub --dry-run --json
```

Repeat `--adb-pubkey` for additional **public** keys. Use Android RSA public
keys; `ssh-ed25519` lines require a compatible daemon, not stock RSA-only
adbd. Key comments are removed. SHA-256 fingerprints cover decoded public
key blobs. Remove `--dry-run` to create a new output file. The builder
appends a newc archive without recompressing the existing gzip or LZ4
ramdisk. Legacy LZ4 must end at a block boundary. Signed images and nonzero
trailers are refused; signing, verification and flashing are separate steps.

**Boot prerequisite:** stock init does not load `overlay.d`. The target must
load these actions, expand `${MAGISKTMP}` for its `overlay.d/sbin` files,
permit the synchronous shell action and start adbd after `post-fs-data`.
The hook replaces the authorized-key file on each boot, restores its labels
and requests `mtp,adb`. It does not change ADB authentication. Only embed
keys trusted for the image's entire lifetime, including after data wipes.
Removing a key requires replacing the image. Offline receipts prove image
contents, not target compatibility, boot order or successful authorization.
