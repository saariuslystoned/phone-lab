"""Vendor-neutral subprocess extension boundary validators (D13).

Pure-Python schema and result validation helpers ONLY — this module contains
NO plugin runtime, NO subprocess launcher, and NO dynamic code loader.

Contract:
- One versioned JSON request -> one bounded, validated JSON result.
- Explicit argv execution (no shell), explicit timeouts, bounded output bytes,
  and sanitized diagnostics.
- Parsers consume artifacts only and may never propose lifecycle actions.
- Lifecycle adapters propose allowlisted actions that core validates under
  lease and role policy; adapter-supplied PIDs or cleanup paths are NEVER
  treated as authority.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path, PurePosixPath
from typing import Any, Collection, Mapping, Sequence

from .adb import redact_text
from .evidence import VALID_CLAIMS, VALID_EVIDENCE_TIERS, VALID_VERDICTS

EXTENSION_REQUEST_SCHEMA = "phonelab.extension-request.v1"
EXTENSION_RESULT_SCHEMA = "phonelab.extension-result.v1"

ALLOWED_EXTENSION_KINDS: tuple[str, ...] = ("parser", "lifecycle_adapter")
ALLOWED_LIFECYCLE_ACTIONS: frozenset[str] = frozenset(
    {
        "prepare_check",
        "verify_state",
        "capture_artifact",
        "request_restore",
        "request_handoff",
    }
)
_LAB_ONLY_LIFECYCLE_ACTIONS: frozenset[str] = frozenset({"prepare_check", "request_restore"})

DEFAULT_MAX_TIMEOUT_S = 60.0
DEFAULT_MAX_OUTPUT_BYTES = 262_144  # 256 KiB

_FORBIDDEN_AUTHORITY_KEYS: frozenset[str] = frozenset(
    {
        "pid",
        "pids",
        "ppid",
        "pgid",
        "cleanup_path",
        "cleanup_paths",
        "delete_path",
        "delete_paths",
        "rm_path",
        "kill_pid",
        "kill_pids",
        "shell",
        "executable",
        "su",
        "sudo",
        "root",
        "serial",
        "adb_serial",
        "wireless_serial",
        "lease_token",
        "token",
        "env_override",
    }
)
_SHELL_BINARIES = frozenset({"sh", "bash", "zsh", "dash", "ksh", "cmd", "cmd.exe", "powershell", "powershell.exe"})
_SHELL_EXEC_FLAGS = frozenset({"-c", "/c", "-lc", "-command"})
_GLOB_CHARS = frozenset({"*", "?", "[", "]"})
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_HOST_PATH_RE = re.compile(r"/(?:Users|home)/(?!<)[A-Za-z0-9._-]+(?:/[^\s'\",;)]*)?")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


class BoundaryValidationError(ValueError):
    """Raised when an extension request or result violates the boundary contract."""

    def __init__(self, message: str, *, code: str = "BOUNDARY_INVALID") -> None:
        super().__init__(message)
        self.code = code


def sanitize_diagnostic(text: str, *, max_len: int = 512) -> str:
    """Redact serials, LAN endpoints, host user paths, and control characters."""
    cleaned = _CTRL_RE.sub(" ", str(text or ""))
    cleaned = redact_text(cleaned)
    cleaned = _HOST_PATH_RE.sub("<host-path>", cleaned)
    cleaned = " ".join(cleaned.split())
    limit = max(16, int(max_len))
    if len(cleaned) > limit:
        return cleaned[: limit - 3] + "..."
    return cleaned


def _reject_authority_keys(obj: Any, where: str) -> None:
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            k_low = str(key).strip().lower()
            if k_low in _FORBIDDEN_AUTHORITY_KEYS:
                raise BoundaryValidationError(
                    f"forbidden authority field {key!r} in {where}",
                    code="AUTHORITY_FIELD_REJECTED",
                )
            _reject_authority_keys(value, f"{where}.{key}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _reject_authority_keys(item, f"{where}[{idx}]")


def _validate_relative_artifact_ref(
    raw_ref: Any,
    *,
    where: str,
    allowed_roots: Sequence[Path] | None = None,
) -> str:
    if not isinstance(raw_ref, str) or not raw_ref.strip():
        raise BoundaryValidationError(f"{where} must be a non-empty relative path string", code="INVALID_ARTIFACT_REF")
    ref = raw_ref.strip()
    if "\x00" in ref or "\\" in ref:
        raise BoundaryValidationError(f"{where} contains forbidden separator or NUL", code="INVALID_ARTIFACT_REF")
    if any(ch in ref for ch in _GLOB_CHARS):
        raise BoundaryValidationError(f"{where} must not contain glob wildcards", code="INVALID_ARTIFACT_REF")
    if ref.startswith("/") or (len(ref) >= 2 and ref[1] == ":"):
        raise BoundaryValidationError(f"{where} must be relative, not absolute", code="ARTIFACT_TRAVERSAL_REJECTED")
    parts = PurePosixPath(ref).parts
    if not parts or ".." in parts:
        raise BoundaryValidationError(f"{where} contains parent traversal", code="ARTIFACT_TRAVERSAL_REJECTED")
    norm = PurePosixPath(*parts).as_posix()

    if allowed_roots:
        resolved_ok = False
        for root in allowed_roots:
            root_resolved = root.resolve()
            candidate = root_resolved / norm
            if candidate.is_symlink():
                raise BoundaryValidationError(
                    f"{where} must not be a symlink", code="ARTIFACT_SYMLINK_REJECTED"
                )
            try:
                candidate.resolve().relative_to(root_resolved)
            except ValueError:
                continue
            resolved_ok = True
            break
        if not resolved_ok:
            raise BoundaryValidationError(
                f"{where} escapes allowed artifact roots", code="ARTIFACT_TRAVERSAL_REJECTED"
            )
    return norm


def _validate_argv(argv: Any) -> list[str]:
    if not isinstance(argv, (list, tuple)) or not argv:
        raise BoundaryValidationError(
            "argv must be a non-empty list of strings (shell strings are forbidden)",
            code="INVALID_ARGV",
        )
    out: list[str] = []
    for idx, tok in enumerate(argv):
        if not isinstance(tok, str) or not tok:
            raise BoundaryValidationError(f"argv[{idx}] must be a non-empty string", code="INVALID_ARGV")
        if _CTRL_RE.search(tok):
            raise BoundaryValidationError(f"argv[{idx}] contains forbidden control characters", code="INVALID_ARGV")
        out.append(tok)

    exe_name = PurePosixPath(out[0].replace("\\", "/")).name.lower()
    if exe_name in _SHELL_BINARIES and any(tok.lower() in _SHELL_EXEC_FLAGS for tok in out[1:3]):
        raise BoundaryValidationError(
            "shell execution wrappers are forbidden; supply explicit argv",
            code="SHELL_EXEC_FORBIDDEN",
        )
    return out


def validate_extension_request(
    payload: Mapping[str, Any],
    *,
    allowed_artifact_roots: Sequence[str | Path] | None = None,
    max_timeout_s: float = DEFAULT_MAX_TIMEOUT_S,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> dict[str, Any]:
    """Validate one `phonelab.extension-request.v1` JSON request without executing anything."""
    if not isinstance(payload, Mapping):
        raise BoundaryValidationError("request must be a JSON object", code="INVALID_REQUEST")
    if payload.get("schema") != EXTENSION_REQUEST_SCHEMA:
        raise BoundaryValidationError(
            f"request schema must be {EXTENSION_REQUEST_SCHEMA!r}",
            code="INVALID_SCHEMA",
        )
    _reject_authority_keys(payload, "request")

    kind = str(payload.get("kind") or "").strip().lower()
    if kind not in ALLOWED_EXTENSION_KINDS:
        raise BoundaryValidationError(
            f"request kind must be one of {ALLOWED_EXTENSION_KINDS}, got {kind!r}",
            code="INVALID_KIND",
        )

    adapter_id = str(payload.get("adapter_id") or "").strip()
    if not _SAFE_NAME_RE.fullmatch(adapter_id):
        raise BoundaryValidationError("adapter_id must be a safe identifier", code="INVALID_ADAPTER_ID")

    argv = _validate_argv(payload.get("argv"))

    raw_timeout = payload.get("timeout_s")
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise BoundaryValidationError("timeout_s must be a positive number", code="INVALID_TIMEOUT")
    timeout_s = float(raw_timeout)
    if not math.isfinite(timeout_s) or timeout_s <= 0.0 or timeout_s > float(max_timeout_s):
        raise BoundaryValidationError(
            f"timeout_s must be in (0, {max_timeout_s}], got {raw_timeout!r}",
            code="INVALID_TIMEOUT",
        )

    raw_limit = payload.get("max_output_bytes", max_output_bytes)
    if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit <= 0 or raw_limit > int(max_output_bytes):
        raise BoundaryValidationError(
            f"max_output_bytes must be an int in [1, {max_output_bytes}], got {raw_limit!r}",
            code="INVALID_OUTPUT_LIMIT",
        )

    artifact_only = bool(payload.get("artifact_only", kind == "parser"))
    if kind == "parser" and not artifact_only:
        raise BoundaryValidationError(
            "parser extensions must consume artifacts only (artifact_only=true)",
            code="PARSER_MUST_BE_ARTIFACT_ONLY",
        )

    roots = [Path(r) for r in allowed_artifact_roots] if allowed_artifact_roots else None
    raw_refs = payload.get("artifact_refs") or []
    if not isinstance(raw_refs, list):
        raise BoundaryValidationError("artifact_refs must be a list", code="INVALID_ARTIFACT_REF")
    refs = [
        _validate_relative_artifact_ref(ref, where=f"request.artifact_refs[{i}]", allowed_roots=roots)
        for i, ref in enumerate(raw_refs)
    ]

    return {
        "schema": EXTENSION_REQUEST_SCHEMA,
        "kind": kind,
        "adapter_id": adapter_id,
        "argv": argv,
        "timeout_s": timeout_s,
        "max_output_bytes": raw_limit,
        "artifact_only": artifact_only,
        "artifact_refs": refs,
        "params": dict(payload.get("params") or {}) if isinstance(payload.get("params"), Mapping) else {},
    }


def _validate_metrics(raw_metrics: Any) -> list[dict[str, Any]]:
    if raw_metrics is None:
        return []
    if not isinstance(raw_metrics, list):
        raise BoundaryValidationError("metrics must be a list", code="INVALID_METRICS")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_metrics):
        if not isinstance(item, Mapping):
            raise BoundaryValidationError(f"metrics[{idx}] must be an object", code="INVALID_METRICS")
        name = str(item.get("name") or "").strip()
        if not _SAFE_NAME_RE.fullmatch(name):
            raise BoundaryValidationError(f"metrics[{idx}].name is invalid", code="INVALID_METRICS")
        value = item.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise BoundaryValidationError(f"metrics[{idx}].value must be a finite number", code="INVALID_METRICS")
        unit = str(item.get("unit") or "").strip()
        if not unit or len(unit) > 32:
            raise BoundaryValidationError(f"metrics[{idx}].unit is required", code="METRIC_UNIT_REQUIRED")
        out.append({"name": name, "value": float(value), "unit": unit})
    return out


def _validate_evidence_list(raw_evidence: Any) -> list[dict[str, Any]]:
    if raw_evidence is None:
        return []
    if not isinstance(raw_evidence, list):
        raise BoundaryValidationError("evidence must be a list", code="INVALID_EVIDENCE")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_evidence):
        if not isinstance(item, Mapping):
            raise BoundaryValidationError(f"evidence[{idx}] must be an object", code="INVALID_EVIDENCE")
        claim = str(item.get("claim") or "")
        verdict = str(item.get("verdict") or "")
        tier = str(item.get("evidence_tier") or "")
        if claim not in VALID_CLAIMS:
            raise BoundaryValidationError(f"evidence[{idx}].claim invalid: {claim!r}", code="INVALID_EVIDENCE")
        if verdict not in VALID_VERDICTS:
            raise BoundaryValidationError(f"evidence[{idx}].verdict invalid: {verdict!r}", code="INVALID_EVIDENCE")
        if tier not in VALID_EVIDENCE_TIERS:
            raise BoundaryValidationError(
                f"evidence[{idx}].evidence_tier invalid: {tier!r}", code="INVALID_EVIDENCE"
            )
        out.append(
            {
                "claim": claim,
                "verdict": verdict,
                "evidence_tier": tier,
                "source": sanitize_diagnostic(str(item.get("source") or "unknown"), max_len=128),
                "limitations": [sanitize_diagnostic(str(x), max_len=256) for x in (item.get("limitations") or [])],
            }
        )
    return out


def _validate_errors(raw_errors: Any) -> list[dict[str, str]]:
    if raw_errors is None:
        return []
    if not isinstance(raw_errors, list):
        raise BoundaryValidationError("errors must be a list", code="INVALID_ERRORS")
    out: list[dict[str, str]] = []
    for idx, item in enumerate(raw_errors):
        if isinstance(item, str):
            out.append({"code": "ERROR", "message": sanitize_diagnostic(item)})
            continue
        if not isinstance(item, Mapping):
            raise BoundaryValidationError(f"errors[{idx}] must be an object or string", code="INVALID_ERRORS")
        code = str(item.get("code") or "ERROR").strip()[:64] or "ERROR"
        msg = sanitize_diagnostic(str(item.get("message") or ""))
        out.append({"code": code, "message": msg})
    return out


def _validate_proposed_actions(
    raw_actions: Any,
    *,
    kind: str | None,
    role: str,
    lease_active: bool,
    roots: Sequence[Path] | None,
) -> list[dict[str, Any]]:
    if raw_actions is None:
        return []
    if not isinstance(raw_actions, list):
        raise BoundaryValidationError("proposed_actions must be a list", code="INVALID_ACTION")
    if raw_actions and kind == "parser":
        raise BoundaryValidationError(
            "parser extensions may not propose lifecycle actions",
            code="PARSER_ACTION_FORBIDDEN",
        )
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_actions):
        if not isinstance(item, Mapping):
            raise BoundaryValidationError(f"proposed_actions[{idx}] must be an object", code="INVALID_ACTION")
        action = str(item.get("action") or "").strip().lower()
        if action not in ALLOWED_LIFECYCLE_ACTIONS:
            raise BoundaryValidationError(
                f"proposed_actions[{idx}].action {action!r} is not allowlisted",
                code="ACTION_NOT_ALLOWLISTED",
            )
        target: str | None = None
        if item.get("target") is not None:
            target = _validate_relative_artifact_ref(
                item.get("target"), where=f"result.proposed_actions[{idx}].target", allowed_roots=roots
            )
        reason = sanitize_diagnostic(str(item.get("reason") or ""), max_len=256)

        if not lease_active:
            decision = "requires_lease"
        elif role != "lab" and action in _LAB_ONLY_LIFECYCLE_ACTIONS:
            decision = "blocked_role_personal"
        else:
            decision = "approved_for_core_validation"

        out.append(
            {
                "action": action,
                "target": target,
                "reason": reason,
                "core_decision": decision,
            }
        )
    return out


def validate_extension_result(
    raw: bytes | str | Mapping[str, Any],
    *,
    request: Mapping[str, Any] | None = None,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    allowed_artifact_refs: Collection[str] | None = None,
    allowed_artifact_roots: Sequence[str | Path] | None = None,
    role: str = "personal",
    lease_active: bool = False,
) -> dict[str, Any]:
    """Validate one bounded `phonelab.extension-result.v1` JSON payload."""
    if role not in ("personal", "lab"):
        raise BoundaryValidationError(f"invalid device role {role!r}", code="INVALID_ROLE")

    eff_limit = int(
        request.get("max_output_bytes", max_output_bytes) if request is not None else max_output_bytes
    )
    if eff_limit <= 0:
        raise BoundaryValidationError("max_output_bytes must be positive", code="INVALID_OUTPUT_LIMIT")

    if isinstance(raw, (bytes, bytearray)):
        if len(raw) > eff_limit:
            raise BoundaryValidationError(
                f"extension output exceeds limit ({len(raw)} > {eff_limit} bytes)",
                code="OUTPUT_LIMIT_EXCEEDED",
            )
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BoundaryValidationError(f"invalid extension result JSON: {exc}", code="INVALID_JSON") from None
    elif isinstance(raw, str):
        encoded_len = len(raw.encode("utf-8"))
        if encoded_len > eff_limit:
            raise BoundaryValidationError(
                f"extension output exceeds limit ({encoded_len} > {eff_limit} bytes)",
                code="OUTPUT_LIMIT_EXCEEDED",
            )
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise BoundaryValidationError(f"invalid extension result JSON: {exc}", code="INVALID_JSON") from None
    elif isinstance(raw, Mapping):
        encoded_len = len(json.dumps(dict(raw), separators=(",", ":")).encode("utf-8"))
        if encoded_len > eff_limit:
            raise BoundaryValidationError(
                f"extension output exceeds limit ({encoded_len} > {eff_limit} bytes)",
                code="OUTPUT_LIMIT_EXCEEDED",
            )
        data = raw
    else:
        raise BoundaryValidationError("extension result must be JSON bytes, str, or mapping", code="INVALID_RESULT")

    if not isinstance(data, Mapping):
        raise BoundaryValidationError("extension result must be a JSON object", code="INVALID_RESULT")
    if data.get("schema") != EXTENSION_RESULT_SCHEMA:
        raise BoundaryValidationError(
            f"result schema must be {EXTENSION_RESULT_SCHEMA!r}",
            code="INVALID_SCHEMA",
        )
    if not isinstance(data.get("ok"), bool):
        raise BoundaryValidationError("result.ok must be a boolean", code="INVALID_RESULT")

    _reject_authority_keys(data, "result")

    req_kind = str(request.get("kind") or "").strip().lower() if request is not None else None
    roots = [Path(r) for r in allowed_artifact_roots] if allowed_artifact_roots else None
    raw_refs = data.get("artifact_refs") or []
    if not isinstance(raw_refs, list):
        raise BoundaryValidationError("artifact_refs must be a list", code="INVALID_ARTIFACT_REF")

    permitted_set = set(allowed_artifact_refs) if allowed_artifact_refs is not None else None
    if permitted_set is None and request is not None and request.get("artifact_refs"):
        permitted_set = set(str(r) for r in request["artifact_refs"])

    norm_refs: list[str] = []
    for idx, ref in enumerate(raw_refs):
        norm = _validate_relative_artifact_ref(ref, where=f"result.artifact_refs[{idx}]", allowed_roots=roots)
        if permitted_set is not None and norm not in permitted_set:
            raise BoundaryValidationError(
                f"result.artifact_refs[{idx}] {norm!r} is not in permitted artifact refs",
                code="ARTIFACT_REF_NOT_PERMITTED",
            )
        norm_refs.append(norm)

    metrics = _validate_metrics(data.get("metrics"))
    evidence = _validate_evidence_list(data.get("evidence"))
    errors = _validate_errors(data.get("errors"))
    proposed_actions = _validate_proposed_actions(
        data.get("proposed_actions"),
        kind=req_kind,
        role=role,
        lease_active=lease_active,
        roots=roots,
    )

    return {
        "schema": EXTENSION_RESULT_SCHEMA,
        "ok": bool(data["ok"]),
        "artifact_refs": norm_refs,
        "metrics": metrics,
        "evidence": evidence,
        "errors": errors,
        "proposed_actions": proposed_actions,
    }
