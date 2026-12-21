# Vendor-Neutral Subprocess Extension Boundary

`phone-lab` defines a strict, schema-only boundary for optional external parsers and lifecycle adapters in [`phonelab/extension_boundary.py`](../phonelab/extension_boundary.py).

**There is NO plugin runtime in `phone-lab`.** The repository ships pure-Python request/result validation helpers only—no dynamic plugin loader, no module discovery, and no embedded subprocess runner.

## Contract Overview

1. **One request -> one bounded result**:
   - Request schema: `phonelab.extension-request.v1`
   - Result schema: `phonelab.extension-result.v1`
   - Validate requests with `validate_extension_request(...)` and results with `validate_extension_result(...)`.
2. **Explicit argv only (no shell)**:
   - `argv` must be a non-empty list of non-empty strings without control characters.
   - Shell strings and shell wrappers (`sh -c`, `bash -c`, `cmd /c`, etc.) are rejected (`SHELL_EXEC_FORBIDDEN`).
3. **Timeouts and bounded output**:
   - Requests declare a finite `timeout_s` within `(0, max_timeout_s]` (default max `60.0` seconds).
   - Requests and results enforce `max_output_bytes` (default max `262144` bytes). Oversized JSON payloads fail closed with `OUTPUT_LIMIT_EXCEEDED`.
4. **Sanitized diagnostics**:
   - All error strings, evidence limitations, and action reasons pass through `sanitize_diagnostic(...)`, scrubbing serials, non-test LAN endpoints, wireless ADB TLS identifiers, local host user paths, and control characters.

## Extension Kinds

### `parser` (Artifact-Only)

- Must declare `artifact_only: true`.
- Consumes only caller-permitted relative `artifact_refs` (absolute paths, `..` traversal, backslashes, NULs, globs, and symlinks are rejected).
- May return:
  - `artifact_refs`: subset of permitted relative refs
  - `metrics`: list of `{name, value, unit}` (`unit` is required on every metric)
  - `evidence`: list of [`phonelab/evidence.py`](../phonelab/evidence.py) records with separate `claim`, `verdict`, and `evidence_tier`
  - `errors`: list of sanitized `{code, message}` objects
- **May never propose lifecycle actions** (`PARSER_ACTION_FORBIDDEN`).

### `lifecycle_adapter` (Allowlisted Proposals Only)

- May include `proposed_actions`, where each entry is restricted to:
  - `prepare_check` (lab role only)
  - `verify_state`
  - `capture_artifact`
  - `request_restore` (lab role only)
  - `request_handoff`
- Core validates every proposal under active lease and device-role policy and records a `core_decision`:
  - `requires_lease` when no lease is active
  - `blocked_role_personal` for lab-only actions on a `personal` device
  - `approved_for_core_validation` when allowlisted and permitted by role/lease
- **Non-authority rule**: Any adapter-supplied `pid`, `pids`, `ppid`, `pgid`, `cleanup_path`, `delete_path`, `rm_path`, `kill_pid`, `shell`, `su`, `sudo`, `root`, `serial`, or `lease_token` anywhere in the request or result is rejected fail-closed (`AUTHORITY_FIELD_REJECTED`). Core remains the sole authority for process ownership, cleanup paths, and device locks.

## Public Clean-Room Separation

Proprietary adapters, vendor signatures, calibration profiles, and private test fixtures remain strictly outside this public MIT repository. Only vendor-neutral schemas and validation helpers live in `phone-lab`.

## Related Contracts

- [`docs/benchmark-recipe.md`](benchmark-recipe.md): session receipts and ABBA/BAAB evaluator consuming validated metrics and evidence
- [`docs/session-journals.md`](session-journals.md): core authority for leases, journals, and teardown
