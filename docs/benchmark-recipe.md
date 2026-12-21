# Reference ABBA/BAAB Benchmark Recipe & Session Receipts

<!-- BEGIN:SKILL_EVIDENCE_BENCHMARKS -->
`phone-lab` uses existing `bench`, `vitals`, and `faults` handlers together with [`phonelab/receipts.py`](../phonelab/receipts.py) to produce reproducible, thermal-gated comparisons and versioned session receipts.

## Session Receipts (`phonelab.session-receipt.v1`)

`build_session_receipt(...)` emits a versioned JSON receipt referencing existing artifacts by SHA-256 hash without copying raw device dumps into public output:

- `schema` / `schema_version`: `phonelab.session-receipt.v1` / `1.0.0`
- `run_id`: opaque identifier (`run-<hex>` or validated token; never serials or host paths)
- `workload` and `variant`: sanitized workload and variant labels
- `timing`: UTC start/end timestamps, `duration_s`, and `clock_source`
- `artifacts`: role, redacted relative reference, `sha256`, byte size, and `visibility` (`private` by default)
- `capabilities`: capability availability map (`available` / `unavailable` / `degraded`)
- `thermals`: redacted summary from [`phonelab/vitals.py`](../phonelab/vitals.py)
- `faults`: redacted diff summary from [`phonelab/faults.py`](../phonelab/faults.py)
- `verification_claims`: list of [`phonelab/evidence.py`](../phonelab/evidence.py) records with separate `claim`, `verdict`, and `evidence_tier`
- `teardown`: `disposition` (`restored`, `owner_edit_preserved`, `wait_restore`, `quarantined`, `not_required`, `failed`), `unresolved_journal`, and `details`
- `redaction`: `status`, `raw_artifacts_private` (defaults to `true`), and `rules_applied`

Use `hash_artifact(path, role=..., base_dir=...)` to hash regular non-symlink files safely. Use `write_session_receipt(receipt, out_dir)` to write private `0o600` atomic `receipt.json` and `summary.txt` (rendered by `format_session_summary(receipt)`).

Keep raw artifacts private by default under `runs/phone-lab-runs/<device-tag>/`. Only sanitized summaries or explicitly reviewed redacted artifacts leave the host.

## Counterbalanced ABBA/BAAB Protocol

Run paired comparisons using seeded `ABBA` / `BAAB` blocks so thermal drift, battery slope, and background noise affect both variants symmetrically.

1. **Generate schedule**:
   ```python
   from phonelab.receipts import plan_abba_schedule

   blocks = plan_abba_schedule(block_count=2, seed=42)
   ```
2. **Collect each slot with identical gates** via `phonelab bench`:
   ```bash
   python3 -m phonelab --device <alias> bench \
     --wait-cool 40 --max-bat 36 --require-unplugged \
     --sample-interval 1.0 --log <slot-vitals.jsonl> --json \
     -- <workload-command>
   ```
   Both `A` and `B` slots must run under identical cooldown ceilings, brightness settings, unplugged requirements, and fault preflight checks.
3. **Assemble slots from existing artifacts** using `build_abba_slot_from_artifacts(variant, vitals_samples=..., before_faults=..., after_faults=..., extra_metrics=..., gate_checks=...)`, which delegates directly to `summarize_vitals` and `diff_fault_snapshots`.
4. **Evaluate paired blocks**:
   ```python
   from phonelab.receipts import evaluate_abba_blocks

   report = evaluate_abba_blocks(
       blocks,
       metric="duration_s",
       gate_spec={
           "require_unplugged": True,
           "max_soc_c": 65.0,
           "require_clean_faults": True,
       },
   )
   ```

## Evaluation Guarantees

- **Identical gates**: Every slot in every block is checked against the same `gate_spec`.
- **Retained raw samples**: Every input slot (including excluded slots) is preserved in `raw_samples`.
- **Explicit exclusions**: Failed gates, missing metrics, invalid patterns/variants, and incomplete pairs are recorded in `exclusions` with concrete reasons—never dropped silently.
- **Paired block deltas**: For each complete valid block, `delta_b_minus_a = mean(B_in_block) - mean(A_in_block)`.
- **Insufficient-data guard**: When fewer than `2` valid paired blocks remain, `evaluate_abba_blocks` returns `status: "insufficient_data"`, `confidence_available: false`, and `summary: null`. Never infer confidence or declare a winner from a single block.
<!-- END:SKILL_EVIDENCE_BENCHMARKS -->

## Related Contracts

- [`docs/session-journals.md`](session-journals.md): session lease and teardown invariants used by `bench --brightness`
- [`docs/extension-boundary.md`](extension-boundary.md): vendor-neutral validation boundary for external parsers
