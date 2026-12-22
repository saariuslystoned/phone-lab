# Durable Session Journals & Owner Handoffs

<!-- BEGIN:SKILL_SESSIONS_HANDOFFS -->
`phone-lab` coordinates device mutations cooperatively on the single host that owns the ADB transport. There is **no background daemon** and **no device-side dead-man timer**.

## Session Modes (D8)

- **`phonelab lock run --device <dev> -- <cmd>`** (lab devices only): Automatically opens a durable `0o600` session journal bound to the lease generation, exports `PHONELAB_SESSION_JOURNAL_ID` and lease credentials to the child process, stops verified session-owned processes on exit/cancellation, restores journaled settings in reverse order, and removes only recorded run-owned files.
- **`phonelab lock acquire --device <dev> --session --owner <owner> --ttl 900`**: Opens a persistent multi-turn session journal bound to the lease generation. Finalize it with `phonelab lock release --device <dev> --owner <owner>`.
- **Nested `lock run` inside `--session`**: Opens a child journal (`mode="child"`) that records and restores only its own changes back to the outer session's applied values. It **never** finalizes the outer session.
- **Fail-closed mutation gate**: Covered mutations (`music_volume`, `music_mute`, `brightness`, `brightness_mode`, `accelerometer_rotation`, `user_rotation`, `stay_awake`, `wake`) require both an active lease and an open session journal. Unleased calls, D4 auto-short leases, and persistent leases acquired without `--session` are refused (exit `3`) with a next-action hint pointing to `lock run` or `lock acquire --session`.
- **`bench --brightness`**: Shares the active `lock run` or `--session` journal when one is open, refuses a non-session persistent lease, and opens a scoped single-authority journal when running directly so there are never competing restore authorities.

## Persistence, Owner-Edit Protection, and TTL Guidance

- Before applying any mutation, `phone-lab` durably writes (`O_NOFOLLOW`, `0o600`, `fsync`, atomic `os.replace`) a `pending` record containing device identity, boot context, lease generation, original value, and intended value, then records completion (`applied`) separately.
- Normal teardown and crash recovery apply the same **unchanged-value and owner-edit protection**: if the live value differs from what the session applied, the owner's edit is preserved and never overwritten.
- **No daemon caveat**: An expired persistent `--session` stays unrestored until the next `phonelab` invocation on the authoritative host.
- **Recommended TTL & renew guidance**: For multi-turn agent loops, prefer `lock run` for self-contained commands. For persistent `--session` leases, use `--ttl 900` (15 minutes) and call `phonelab lock renew` every ~`300` seconds (one-third of TTL).
- **`lock reconcile`**: Checks and recovers retained journals **before** clearing expired persistent leases or quarantine. If recovery is uncertain, quarantine and journal remain intact and the command exits `20` (`WAIT_RESTORE`).

## Personal-Role Default & Fail-Closed Recovery (D9)

- Unlisted devices default to `role="personal"`. Unknown roles fail closed (exit `3`).
- `lock status` and `devices` surface unresolved journals and `WAIT_RESTORE` state clearly.
- Automatic recovery runs only with confirmed device identity, exclusive authority, safe inactivity, and unchanged session-applied values.
- Reboots invalidate transient process ownership and require revalidation of persistent settings before restoration.

## Structured Owner Handoffs (`exit 20`, D10)

Exit code `20` is reserved for structured owner handoffs requiring human action (no resident handoff service, at most 1 bounded confirmation attempt):

| Code | Meaning |
| --- | --- |
| `WAIT_UNLOCK` | Device screen is locked; human unlock required. |
| `WAIT_AUTH` | Biometric, PIN, passcode, or account prompt pending. |
| `WAIT_USB_REPLUG` | Transport disconnected/offline; physical USB replug required. |
| `WAIT_RSA` | ADB RSA host-key prompt awaiting acceptance on device. |
| `WAIT_SETUP_WIZARD` | Setup wizard is blocking automation. |
| `WAIT_RESTORE` | Journal recovery is uncertain or incomplete; journal retained. |

Every exit-20 handoff emits `handoff_code`, redacted `device` alias, `explanation`, and an idempotent `resume_instruction`.
<!-- END:SKILL_SESSIONS_HANDOFFS -->
