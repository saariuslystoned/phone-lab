"""Versioned session receipts, concise summaries, and ABBA/BAAB bench evaluator (D12).

- Emits `phonelab.session-receipt.v1` JSON + short human summary referencing
  existing artifacts by SHA-256 hash while keeping raw artifacts private by default.
- Provides a pure-Python ABBA/BAAB schedule generator and paired-block evaluator
  reusing `phonelab.vitals.summarize_vitals` and `phonelab.faults.diff_fault_snapshots`.
- Refuses to infer confidence from fewer than 2 valid paired blocks (`"insufficient_data"`).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import random
import re
import secrets
import statistics
from pathlib import Path
from typing import Any, Mapping, Sequence

from .evidence import VALID_CLAIMS, VALID_EVIDENCE_TIERS, VALID_VERDICTS
from .faults import diff_fault_snapshots
from .handoff import validate_failure_outcome
from .journal import StateResult
from .provenance import _scrub_paths, collect_runtime_provenance, validate_runtime_provenance
from .vitals import redact_obj, summarize_vitals

RECEIPT_SCHEMA = "phonelab.session-receipt.v1"
RECEIPT_SCHEMA_VERSION = "1.0.0"
BENCH_COMPARISON_SCHEMA = "phonelab.abba-comparison.v1"

VALID_VARIANTS: tuple[str, ...] = ("A", "B")
VALID_ABBA_PATTERNS: tuple[str, ...] = ("ABBA", "BAAB")
VALID_TEARDOWN_DISPOSITIONS = frozenset(
    {
        "restored",
        "owner_edit_preserved",
        "wait_restore",
        "quarantined",
        "not_required",
        "failed",
    }
)
# Dispositions that admit teardown did not finish; the only ones valid with an incomplete required check.
_INCOMPLETE_TEARDOWN_DISPOSITIONS = frozenset({"wait_restore", "quarantined", "failed"})
VALID_REDACTION_STATUSES = frozenset({"redacted", "partial", "unredacted"})
VALID_ARTIFACT_VISIBILITIES = frozenset({"private", "redacted_public"})

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _generate_opaque_run_id() -> str:
    return f"run-{secrets.token_hex(8)}"


def _validate_run_id(run_id: str | None) -> str:
    if run_id is None:
        return _generate_opaque_run_id()
    cleaned = str(run_id).strip()
    if not _RUN_ID_RE.fullmatch(cleaned):
        raise ValueError(f"run_id must be an opaque token matching {_RUN_ID_RE.pattern}, got {run_id!r}")
    return cleaned


def hash_artifact(
    path: str | Path,
    *,
    role: str = "artifact",
    base_dir: str | Path | None = None,
    public_ref: str | None = None,
    visibility: str = "private",
) -> dict[str, Any]:
    """Hash a regular non-symlink artifact file and return a privacy-safe descriptor."""
    if visibility not in VALID_ARTIFACT_VISIBILITIES:
        raise ValueError(f"invalid visibility {visibility!r}; expected one of {sorted(VALID_ARTIFACT_VISIBILITIES)}")
    p = Path(path)
    if p.is_symlink():
        raise ValueError(f"refusing to hash symlink artifact: {p.name}")
    if not p.is_file():
        raise FileNotFoundError(f"artifact not found: {p.name}")

    digest = hashlib.sha256()
    size = 0
    with p.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)

    if public_ref is not None:
        ref = public_ref
    elif base_dir is not None:
        try:
            ref = p.resolve().relative_to(Path(base_dir).resolve()).as_posix()
        except ValueError:
            ref = p.name
    else:
        ref = p.name

    return {
        "role": str(role).strip() or "artifact",
        "ref": _scrub_paths(ref),
        "sha256": digest.hexdigest(),
        "bytes": size,
        "visibility": visibility,
    }


def _normalize_claim(item: Mapping[str, Any]) -> dict[str, Any]:
    claim = str(item.get("claim") or "")
    verdict = str(item.get("verdict") or "")
    tier = str(item.get("evidence_tier") or "")
    if claim not in VALID_CLAIMS:
        raise ValueError(f"invalid verification claim {claim!r}; expected one of {VALID_CLAIMS}")
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"invalid verification verdict {verdict!r}; expected one of {VALID_VERDICTS}")
    if tier not in VALID_EVIDENCE_TIERS:
        raise ValueError(f"invalid evidence_tier {tier!r}; expected one of {VALID_EVIDENCE_TIERS}")
    return _scrub_paths(
        {
            "claim": claim,
            "verdict": verdict,
            "evidence_tier": tier,
            "source": str(item.get("source") or "unknown"),
            "freshness": dict(item.get("freshness") or {"status": "unknown"}),
            "process_binding": dict(item.get("process_binding") or {"bound": False}),
            "limitations": list(item.get("limitations") or []),
        }
    )


def _normalize_artifacts(
    artifacts: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in artifacts or ():
        sha = str(raw.get("sha256") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError(f"artifact descriptor requires 64-hex sha256, got {raw.get('sha256')!r}")
        vis = str(raw.get("visibility") or "private").strip().lower()
        if vis not in VALID_ARTIFACT_VISIBILITIES:
            raise ValueError(f"invalid artifact visibility {vis!r}")
        size = int(raw.get("bytes", 0))
        if size < 0:
            raise ValueError(f"artifact bytes must be >= 0, got {size}")
        out.append(
            {
                "role": str(raw.get("role") or "artifact").strip() or "artifact",
                "ref": _scrub_paths(str(raw.get("ref") or "artifact")),
                "sha256": sha,
                "bytes": size,
                "visibility": vis,
            }
        )
    return out


def _normalize_state_checks(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Rebuild results from their closed vocabulary; any extra field, such as a baseline, is refused."""
    results = [StateResult.from_record(item) for item in items]
    if not results:
        raise ValueError("state_checks must not be empty; omit it when no check was recorded")
    if len({r.check_id for r in results}) != len(results):
        raise ValueError("state results must have unique check ids")
    return {
        "complete": not any(r.blocks_completion for r in results),
        "results": [r.to_record() for r in results],
    }


def _iso_utc(epoch: float | None) -> str | None:
    if epoch is None or isinstance(epoch, bool):
        return None
    val = float(epoch)
    if not math.isfinite(val):
        return None
    return dt.datetime.fromtimestamp(val, tz=dt.timezone.utc).isoformat(timespec="milliseconds")


def build_session_receipt(
    *,
    workload: str,
    variant: str,
    run_id: str | None = None,
    started_at_epoch: float | None = None,
    ended_at_epoch: float | None = None,
    clock_source: str = "wall_utc",
    artifacts: Sequence[Mapping[str, Any]] | None = None,
    capabilities: Mapping[str, Any] | None = None,
    thermals: Mapping[str, Any] | None = None,
    faults: Mapping[str, Any] | None = None,
    verification_claims: Sequence[Mapping[str, Any]] | None = None,
    teardown_disposition: str = "not_required",
    unresolved_journal: bool = False,
    teardown_details: str = "",
    redaction_status: str = "redacted",
    redaction_rules: Sequence[str] = ("serial", "tcp_endpoint", "adb_tls", "host_path"),
    raw_artifacts_private: bool = True,
    state_checks: Sequence[Mapping[str, Any]] | None = None,
    failure_outcome: Mapping[str, Any] | None = None,
    runtime_provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a versioned `phonelab.session-receipt.v1` dictionary.

    Raw artifacts remain private by default (`raw_artifacts_private=True`). `state_checks` takes the
    redacted results from `journal.complete_state_checks` or `finalize_journal`; the receipt has a
    `state_checks` section only when it is given. `failure_outcome`, when provided, is validated
    against the closed 8-class failure taxonomy and omitted when `None`.
    """
    oid = _validate_run_id(run_id)
    if not str(workload).strip():
        raise ValueError("workload must be non-empty")
    if not str(variant).strip():
        raise ValueError("variant must be non-empty")
    if teardown_disposition not in VALID_TEARDOWN_DISPOSITIONS:
        raise ValueError(
            f"invalid teardown_disposition {teardown_disposition!r}; "
            f"expected one of {sorted(VALID_TEARDOWN_DISPOSITIONS)}"
        )
    if redaction_status not in VALID_REDACTION_STATUSES:
        raise ValueError(
            f"invalid redaction_status {redaction_status!r}; "
            f"expected one of {sorted(VALID_REDACTION_STATUSES)}"
        )

    duration_s: float | None = None
    if started_at_epoch is not None and ended_at_epoch is not None:
        duration_s = round(max(0.0, float(ended_at_epoch) - float(started_at_epoch)), 6)

    norm_artifacts = _normalize_artifacts(artifacts)
    norm_claims = [_normalize_claim(c) for c in (verification_claims or ())]

    norm_state = _normalize_state_checks(state_checks) if state_checks is not None else None
    if (
        norm_state is not None
        and not norm_state["complete"]
        and teardown_disposition not in _INCOMPLETE_TEARDOWN_DISPOSITIONS
    ):
        raise ValueError(
            f"a required state check is not restored; teardown_disposition must be one of "
            f"{sorted(_INCOMPLETE_TEARDOWN_DISPOSITIONS)}"
        )

    norm_failure = (
        _scrub_paths(validate_failure_outcome(failure_outcome))
        if failure_outcome is not None
        else None
    )
    norm_provenance = (
        validate_runtime_provenance(runtime_provenance, scrub_paths=True)
        if runtime_provenance is not None
        else validate_runtime_provenance(collect_runtime_provenance(redact_paths=True), scrub_paths=True)
    )

    receipt: dict[str, Any] = {
        "schema": RECEIPT_SCHEMA,
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "run_id": oid,
        "workload": _scrub_paths(str(workload).strip()),
        "variant": _scrub_paths(str(variant).strip()),
        "timing": {
            "started_at": _iso_utc(started_at_epoch),
            "ended_at": _iso_utc(ended_at_epoch),
            "duration_s": duration_s,
            "clock_source": str(clock_source),
        },
        "artifacts": norm_artifacts,
        "capabilities": _scrub_paths(dict(capabilities or {})),
        "thermals": _scrub_paths(dict(thermals or {})),
        "faults": _scrub_paths(dict(faults or {})),
        "verification_claims": norm_claims,
        "teardown": {
            "disposition": teardown_disposition,
            "unresolved_journal": bool(unresolved_journal),
            "details": _scrub_paths(str(teardown_details or "").strip()),
        },
        "redaction": {
            "status": redaction_status,
            "raw_artifacts_private": bool(raw_artifacts_private),
            "rules_applied": [str(r) for r in redaction_rules],
        },
    }
    if norm_state is not None:
        receipt["state_checks"] = norm_state
    if norm_failure is not None:
        receipt["failure_outcome"] = norm_failure
    receipt["runtime_provenance"] = norm_provenance
    return redact_obj(receipt)


def validate_session_receipt(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a `phonelab.session-receipt.v1` dictionary, including optional `failure_outcome`.

    Raises `ValueError` on schema or taxonomy violations; keeps receipts without `failure_outcome`
    fully backwards-compatible.
    """
    if not isinstance(receipt, Mapping):
        raise ValueError("session receipt must be a mapping")
    if receipt.get("schema") != RECEIPT_SCHEMA:
        raise ValueError(f"invalid receipt schema {receipt.get('schema')!r}; expected {RECEIPT_SCHEMA!r}")
    schema_version = receipt.get("schema_version")
    if not isinstance(schema_version, str) or not schema_version.strip():
        raise ValueError("receipt schema_version must be a non-empty string")

    oid = _validate_run_id(receipt.get("run_id") if isinstance(receipt.get("run_id"), str) else "")
    workload = receipt.get("workload")
    variant = receipt.get("variant")
    if not isinstance(workload, str) or not workload.strip():
        raise ValueError("receipt workload must be a non-empty string")
    if not isinstance(variant, str) or not variant.strip():
        raise ValueError("receipt variant must be a non-empty string")

    timing = receipt.get("timing")
    if not isinstance(timing, Mapping):
        raise ValueError("receipt timing must be a mapping")
    artifacts = receipt.get("artifacts")
    if not isinstance(artifacts, list):
        raise ValueError("receipt artifacts must be a list")
    norm_artifacts = _normalize_artifacts(artifacts)

    for key in ("capabilities", "thermals", "faults"):
        if not isinstance(receipt.get(key), Mapping):
            raise ValueError(f"receipt {key} must be a mapping")

    claims_raw = receipt.get("verification_claims")
    if not isinstance(claims_raw, list):
        raise ValueError("receipt verification_claims must be a list")
    norm_claims = [_normalize_claim(c) for c in claims_raw]

    teardown = receipt.get("teardown")
    if not isinstance(teardown, Mapping):
        raise ValueError("receipt teardown must be a mapping")
    disposition = teardown.get("disposition")
    if disposition not in VALID_TEARDOWN_DISPOSITIONS:
        raise ValueError(
            f"invalid teardown.disposition {disposition!r}; "
            f"expected one of {sorted(VALID_TEARDOWN_DISPOSITIONS)}"
        )

    redaction = receipt.get("redaction")
    if not isinstance(redaction, Mapping):
        raise ValueError("receipt redaction must be a mapping")
    redaction_status = redaction.get("status")
    if redaction_status not in VALID_REDACTION_STATUSES:
        raise ValueError(
            f"invalid redaction.status {redaction_status!r}; "
            f"expected one of {sorted(VALID_REDACTION_STATUSES)}"
        )

    norm_state: dict[str, Any] | None = None
    if "state_checks" in receipt and receipt["state_checks"] is not None:
        sc = receipt["state_checks"]
        if not isinstance(sc, Mapping) or not isinstance(sc.get("results"), list):
            raise ValueError("receipt state_checks must be a mapping with a results list")
        norm_state = _normalize_state_checks(sc["results"])
        if "complete" in sc and bool(sc["complete"]) != norm_state["complete"]:
            raise ValueError("receipt state_checks.complete does not match check results")
        if not norm_state["complete"] and disposition not in _INCOMPLETE_TEARDOWN_DISPOSITIONS:
            raise ValueError(
                f"a required state check is not restored; teardown.disposition must be one of "
                f"{sorted(_INCOMPLETE_TEARDOWN_DISPOSITIONS)}"
            )

    norm_failure: dict[str, Any] | None = None
    if "failure_outcome" in receipt and receipt["failure_outcome"] is not None:
        norm_failure = _scrub_paths(validate_failure_outcome(receipt["failure_outcome"]))

    norm_provenance: dict[str, Any] | None = None
    if "runtime_provenance" in receipt and receipt["runtime_provenance"] is not None:
        norm_provenance = validate_runtime_provenance(receipt["runtime_provenance"], scrub_paths=True)

    validated: dict[str, Any] = {
        "schema": RECEIPT_SCHEMA,
        "schema_version": schema_version.strip(),
        "run_id": oid,
        "workload": _scrub_paths(workload.strip()),
        "variant": _scrub_paths(variant.strip()),
        "timing": _scrub_paths(dict(timing)),
        "artifacts": norm_artifacts,
        "capabilities": _scrub_paths(dict(receipt["capabilities"])),
        "thermals": _scrub_paths(dict(receipt["thermals"])),
        "faults": _scrub_paths(dict(receipt["faults"])),
        "verification_claims": norm_claims,
        "teardown": {
            "disposition": disposition,
            "unresolved_journal": bool(teardown.get("unresolved_journal", False)),
            "details": _scrub_paths(str(teardown.get("details") or "").strip()),
        },
        "redaction": {
            "status": redaction_status,
            "raw_artifacts_private": bool(redaction.get("raw_artifacts_private", True)),
            "rules_applied": [str(r) for r in (redaction.get("rules_applied") or ())],
        },
    }
    if norm_state is not None:
        validated["state_checks"] = norm_state
    if norm_failure is not None:
        validated["failure_outcome"] = norm_failure
    if norm_provenance is not None:
        validated["runtime_provenance"] = norm_provenance
    return redact_obj(validated)


def format_session_summary(receipt: Mapping[str, Any]) -> str:
    """Render a short human-readable summary from a `phonelab.session-receipt.v1` dict."""
    timing = receipt.get("timing") or {}
    artifacts = receipt.get("artifacts") or []
    caps = receipt.get("capabilities") or {}
    thermals = receipt.get("thermals") or {}
    faults = receipt.get("faults") or {}
    claims = receipt.get("verification_claims") or []
    teardown = receipt.get("teardown") or {}
    redaction = receipt.get("redaction") or {}

    cap_avail = sum(1 for v in caps.values() if v in (True, "available"))
    cap_total = len(caps)
    priv_count = sum(1 for a in artifacts if a.get("visibility", "private") == "private")

    soc_stats = thermals.get("max_soc_c") if isinstance(thermals.get("max_soc_c"), Mapping) else {}
    soc_max = soc_stats.get("max") if soc_stats else thermals.get("max_soc_c")
    fault_verdict = faults.get("verdict") or (
        "clean" if faults.get("clean") is True else ("fault" if faults.get("clean") is False else "unavailable")
    )

    lines = [
        f"run_id: {receipt.get('run_id')} (schema={receipt.get('schema_version')})",
        f"workload: {receipt.get('workload')} | variant: {receipt.get('variant')} | duration_s: {timing.get('duration_s')}",
        f"artifacts: {len(artifacts)} ({priv_count} private) | capabilities: {cap_avail}/{cap_total} available",
        f"thermals: max_soc_c={soc_max} | faults: {fault_verdict}",
    ]
    if claims:
        claim_bits = [
            f"{c.get('claim')}={c.get('verdict')} (tier={c.get('evidence_tier')})"
            for c in claims
        ]
        lines.append("verification: " + "; ".join(claim_bits))
    else:
        lines.append("verification: none")
    state = receipt.get("state_checks")
    if state:
        bits = "; ".join(f"{r['check_id']} {r['category']}={r['status']}" for r in state["results"])
        lines.append(f"state_checks: {'complete' if state['complete'] else 'incomplete'} ({bits})")
    failure = receipt.get("failure_outcome")
    if isinstance(failure, Mapping):
        lines.append(
            f"failure: {failure.get('failure_class')} "
            f"(retryable={str(bool(failure.get('retryable'))).lower()}, "
            f"max_retries={failure.get('max_retries')}, exit_code={failure.get('exit_code')})"
        )
    lines.append(
        f"teardown: {teardown.get('disposition')} (unresolved_journal={bool(teardown.get('unresolved_journal'))})"
    )
    lines.append(
        f"redaction: {redaction.get('status')} (raw_artifacts_private={bool(redaction.get('raw_artifacts_private', True))})"
    )
    rp = receipt.get("runtime_provenance")
    if isinstance(rp, Mapping):
        lines.append(
            f"provenance: sha={(rp.get('git_sha') or 'unknown')[:12]} "
            f"({rp.get('checkout_status', 'unknown')}) "
            f"exec_sha={(rp.get('executable_path_sha256') or 'unknown')[:12]}"
        )
    return "\n".join(lines)


def _write_private_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"refusing to write through symlink: {path.name}")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp), str(path))
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def write_session_receipt(
    receipt: Mapping[str, Any],
    out_dir: str | Path,
    *,
    json_name: str = "receipt.json",
    summary_name: str = "summary.txt",
) -> dict[str, Path]:
    """Atomically write private (`0o600`) receipt JSON and short human summary."""
    base = Path(out_dir)
    json_path = base / json_name
    summary_path = base / summary_name
    _write_private_atomic(json_path, json.dumps(dict(receipt), indent=2) + "\n")
    _write_private_atomic(summary_path, format_session_summary(receipt) + "\n")
    return {"receipt_json": json_path, "summary_txt": summary_path}


def plan_abba_schedule(block_count: int = 2, *, seed: int = 0) -> list[dict[str, Any]]:
    """Generate a seeded counterbalanced ABBA/BAAB schedule."""
    if block_count < 1:
        raise ValueError(f"block_count must be >= 1, got {block_count}")
    rng = random.Random(int(seed))
    blocks: list[dict[str, Any]] = []
    for idx in range(block_count):
        pattern = VALID_ABBA_PATTERNS[rng.randrange(len(VALID_ABBA_PATTERNS))]
        slots = [
            {"slot_index": slot_idx, "variant": variant}
            for slot_idx, variant in enumerate(pattern)
        ]
        blocks.append({"block_index": idx, "pattern": pattern, "slots": slots})
    return blocks


def build_abba_slot_from_artifacts(
    variant: str,
    *,
    vitals_samples: Sequence[dict[str, Any]],
    before_faults: dict[str, Any] | None = None,
    after_faults: dict[str, Any] | None = None,
    extra_metrics: Mapping[str, float] | None = None,
    gate_checks: Mapping[str, bool] | None = None,
    excluded_reason: str | None = None,
) -> dict[str, Any]:
    """Build one ABBA/BAAB slot using existing `vitals` and `faults` helpers."""
    if variant not in VALID_VARIANTS:
        raise ValueError(f"variant must be one of {VALID_VARIANTS}, got {variant!r}")
    vitals_summary = summarize_vitals(vitals_samples)
    fault_diff = (
        diff_fault_snapshots(before_faults, after_faults)
        if before_faults is not None and after_faults is not None
        else None
    )
    metrics: dict[str, float] = {}
    if isinstance(vitals_summary.get("duration_s"), (int, float)):
        metrics["duration_s"] = float(vitals_summary["duration_s"])
    energy = vitals_summary.get("energy") or {}
    if isinstance(energy.get("net_mj"), (int, float)):
        metrics["net_mj"] = float(energy["net_mj"])
    if isinstance(energy.get("estimated_mj"), (int, float)):
        metrics["estimated_mj"] = float(energy["estimated_mj"])
    if extra_metrics:
        for k, v in extra_metrics.items():
            metrics[str(k)] = float(v)
    return {
        "variant": variant,
        "vitals": redact_obj(vitals_summary),
        "faults": redact_obj(fault_diff) if fault_diff is not None else None,
        "metrics": metrics,
        "gate_checks": dict(gate_checks or {}),
        "excluded_reason": excluded_reason,
    }


def _check_slot_gates(
    slot: Mapping[str, Any],
    *,
    metric: str,
    gate_spec: Mapping[str, Any],
) -> tuple[bool, str | None]:
    explicit_excl = slot.get("excluded_reason")
    if explicit_excl:
        return False, str(explicit_excl)

    metrics = slot.get("metrics") or {}
    raw_val = metrics.get(metric)
    if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)) or not math.isfinite(float(raw_val)):
        return False, f"missing_metric:{metric}"

    vitals = slot.get("vitals") or {}
    if gate_spec.get("require_unplugged"):
        if not bool(vitals.get("unplugged_all_valid")):
            return False, "gate_failed:require_unplugged"

    max_soc_c = gate_spec.get("max_soc_c")
    if max_soc_c is not None:
        soc_block = (vitals.get("thermals") or {}).get("max_soc_c") or {}
        soc_max = soc_block.get("max") if isinstance(soc_block, Mapping) else None
        if soc_max is None or float(soc_max) > float(max_soc_c):
            return False, f"gate_failed:max_soc_c>{max_soc_c}"

    if gate_spec.get("require_clean_faults", True):
        faults = slot.get("faults")
        if faults is not None and not bool(faults.get("clean")):
            is_gap = faults.get("status") == "GAP_DETECTED" or faults.get("invalid_evidence") is True
            if (
                is_gap
                and faults.get("status") != "FAULTS_DETECTED"
                and int(faults.get("total_new_faults") or 0) == 0
            ):
                return False, "gate_failed:invalid_evidence_gap"
            return False, "gate_failed:fault_detected"

    required_bool_gates = gate_spec.get("required_checks") or ()
    slot_gates = slot.get("gate_checks") or {}
    for gate_name in required_bool_gates:
        if slot_gates.get(gate_name) is not True:
            return False, f"gate_failed:{gate_name}"

    return True, None


def evaluate_abba_blocks(
    blocks: Sequence[Mapping[str, Any]],
    *,
    metric: str = "duration_s",
    gate_spec: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate paired ABBA/BAAB blocks with identical gates, retained raw samples, and exclusions.

    Never infers confidence from fewer than 2 valid blocks (`status="insufficient_data"`).
    """
    eff_gates = dict(gate_spec or {"require_clean_faults": True})
    raw_samples: list[dict[str, Any]] = []
    exclusions: list[dict[str, Any]] = []
    paired_deltas: list[dict[str, Any]] = []

    for b_idx, block in enumerate(blocks):
        block_index = int(block.get("block_index", b_idx))
        pattern = str(block.get("pattern") or "")
        slots = list(block.get("slots") or ())

        a_vals: list[float] = []
        b_vals: list[float] = []
        block_valid = True

        if pattern and pattern not in VALID_ABBA_PATTERNS:
            exclusions.append(
                {
                    "block_index": block_index,
                    "slot_index": None,
                    "variant": None,
                    "reason": f"invalid_pattern:{pattern}",
                }
            )
            block_valid = False

        for s_idx, slot in enumerate(slots):
            slot_index = int(slot.get("slot_index", s_idx))
            variant = str(slot.get("variant") or "")
            metrics = slot.get("metrics") or {}
            raw_samples.append(
                _scrub_paths(
                    {
                        "block_index": block_index,
                        "slot_index": slot_index,
                        "pattern": pattern,
                        "variant": variant,
                        "value": metrics.get(metric),
                        "metrics": dict(metrics),
                        "vitals": slot.get("vitals"),
                        "faults": slot.get("faults"),
                    }
                )
            )
            if not block_valid:
                continue
            if variant not in VALID_VARIANTS:
                exclusions.append(
                    {
                        "block_index": block_index,
                        "slot_index": slot_index,
                        "variant": variant,
                        "reason": f"invalid_variant:{variant}",
                    }
                )
                continue
            passed, reason = _check_slot_gates(slot, metric=metric, gate_spec=eff_gates)
            if not passed:
                exclusions.append(
                    {
                        "block_index": block_index,
                        "slot_index": slot_index,
                        "variant": variant,
                        "reason": reason or "gate_failed",
                    }
                )
                continue
            val = float(metrics[metric])
            if variant == "A":
                a_vals.append(val)
            else:
                b_vals.append(val)

        if not block_valid:
            continue
        if not a_vals or not b_vals:
            exclusions.append(
                {
                    "block_index": block_index,
                    "slot_index": None,
                    "variant": None,
                    "reason": "incomplete_pair",
                }
            )
            continue

        a_mean = sum(a_vals) / len(a_vals)
        b_mean = sum(b_vals) / len(b_vals)
        delta = b_mean - a_mean
        paired_deltas.append(
            {
                "block_index": block_index,
                "pattern": pattern,
                "a_count": len(a_vals),
                "b_count": len(b_vals),
                "a_mean": round(a_mean, 6),
                "b_mean": round(b_mean, 6),
                "delta_b_minus_a": round(delta, 6),
            }
        )

    valid_count = len(paired_deltas)
    if valid_count < 2:
        return {
            "schema": BENCH_COMPARISON_SCHEMA,
            "status": "insufficient_data",
            "confidence_available": False,
            "reason": f"need >= 2 valid paired blocks for confidence, got {valid_count}",
            "metric": metric,
            "gate_spec": eff_gates,
            "valid_block_count": valid_count,
            "paired_block_deltas": paired_deltas,
            "summary": None,
            "exclusions": exclusions,
            "raw_samples": raw_samples,
        }

    deltas = [float(item["delta_b_minus_a"]) for item in paired_deltas]
    return {
        "schema": BENCH_COMPARISON_SCHEMA,
        "status": "ok",
        "confidence_available": True,
        "reason": None,
        "metric": metric,
        "gate_spec": eff_gates,
        "valid_block_count": valid_count,
        "paired_block_deltas": paired_deltas,
        "summary": {
            "mean_delta_b_minus_a": round(statistics.fmean(deltas), 6),
            "median_delta_b_minus_a": round(statistics.median(deltas), 6),
            "min_delta_b_minus_a": round(min(deltas), 6),
            "max_delta_b_minus_a": round(max(deltas), 6),
            "std_dev": round(statistics.stdev(deltas), 6),
        },
        "exclusions": exclusions,
        "raw_samples": raw_samples,
    }
