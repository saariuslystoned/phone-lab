"""Non-root runtime verification evidence model (D11) and stratified comparisons (D10).

Separates `claim`, `verdict`, and `evidence_tier` so process-mapping checks
can never masquerade as active-renderer proof, and denial/stale/contradictory
or low-tier observations always fail closed to `unavailable`.

`evaluate_comparison` adds an opt-in, caller-supplied `ComparisonPolicy` on top
of the default ABBA/BAAB evaluator in `phonelab.receipts`.
"""
from __future__ import annotations

import math
import random
import re
import statistics
import time
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping, Sequence

from .adb import redact_text

EVIDENCE_SCHEMA = "phonelab.evidence.v1"

CLAIM_LIBRARY_LOADED = "library_loaded"
CLAIM_ACTIVE_RENDERER = "active_renderer"
VALID_CLAIMS: tuple[str, ...] = (CLAIM_LIBRARY_LOADED, CLAIM_ACTIVE_RENDERER)

VERDICT_VERIFIED = "verified"
VERDICT_FALLBACK = "fallback"
VERDICT_UNAVAILABLE = "unavailable"
VALID_VERDICTS: tuple[str, ...] = (
    VERDICT_VERIFIED,
    VERDICT_FALLBACK,
    VERDICT_UNAVAILABLE,
)

TIER_AUTHORITATIVE = "authoritative"
TIER_CORROBORATED = "corroborated"
TIER_PROCESS_MAPPING = "process_mapping"
TIER_OBSERVATIONAL = "observational"
TIER_NONE = "none"
VALID_EVIDENCE_TIERS: tuple[str, ...] = (
    TIER_AUTHORITATIVE,
    TIER_CORROBORATED,
    TIER_PROCESS_MAPPING,
    TIER_OBSERVATIONAL,
    TIER_NONE,
)

DEFAULT_MAX_AGE_S = 30.0

_VENDOR_VULKAN_RE = re.compile(r"/vendor/lib(?:64)?/hw/vulkan\.[^/\s]+\.so")
_WEAK_OBSERVATION_SOURCES = frozenset(
    {
        "staged_file",
        "gfx_counter",
        "graphics_counter",
        "visual_similarity",
        "loader_error",
        "denial",
        "denied",
    }
)
_AUTHORITATIVE_SOURCES = frozenset(
    {
        "authoritative_renderer_trace",
        "renderer_trace",
        "graphics_env_trace",
        "driver_telemetry_active",
    }
)
_CORROBORATING_SOURCES = frozenset(
    {
        "corroboration",
        "independent_corroboration",
        "proc_maps",
        "gpu_driver_log",
        "egl_trace",
        "vulkan_layer_trace",
    }
)


def is_fallback_library_path(path: str) -> bool:
    """Return True if a mapped library path matches known fallback/vendor Vulkan drivers."""
    low = path.lower()
    if "swiftshader" in low or "pastel" in low:
        return True
    return bool(_VENDOR_VULKAN_RE.search(path))


def _compile_pattern(pattern: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern)
    except re.error:
        return re.compile(re.escape(pattern))


def _coerce_epoch(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    if fval != fval or fval in (float("inf"), float("-inf")):
        return None
    return fval


def _assess_freshness(
    observed_at_epoch: float | None,
    *,
    now_epoch: float,
    max_age_s: float,
) -> dict[str, Any]:
    obs = _coerce_epoch(observed_at_epoch)
    limit = max(0.0, float(max_age_s))
    if obs is None:
        return {
            "status": "unknown",
            "age_s": None,
            "max_age_s": limit,
            "observed_at_epoch": None,
        }
    age_s = max(0.0, now_epoch - obs)
    if obs > now_epoch + 5.0:
        return {
            "status": "stale",
            "age_s": round(now_epoch - obs, 3),
            "max_age_s": limit,
            "observed_at_epoch": obs,
        }
    return {
        "status": "fresh" if age_s <= limit else "stale",
        "age_s": round(age_s, 3),
        "max_age_s": limit,
        "observed_at_epoch": obs,
    }


def _assess_binding(
    *,
    package: str,
    pid: int | None,
    expected_pid: int | None = None,
    launch_id: str | None = None,
    expected_launch_id: str | None = None,
    obs_package: str | None = None,
) -> dict[str, Any]:
    reasons: list[str] = []
    if obs_package is not None and obs_package != package:
        reasons.append(f"package_mismatch:{obs_package}!={package}")
    if pid is None or isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        reasons.append("pid_missing")
    elif expected_pid is not None and pid != expected_pid:
        reasons.append(f"pid_mismatch:{pid}!={expected_pid}")
    if expected_launch_id is not None:
        if not launch_id:
            reasons.append("launch_id_missing")
        elif launch_id != expected_launch_id:
            reasons.append(f"launch_id_mismatch:{launch_id}!={expected_launch_id}")
    bound = len(reasons) == 0
    return {
        "bound": bound,
        "package": package,
        "pid": pid,
        "expected_pid": expected_pid,
        "launch_id": launch_id,
        "expected_launch_id": expected_launch_id,
        "reason": "bound" if bound else "; ".join(reasons),
    }


def _base_record(
    *,
    claim: str,
    verdict: str,
    evidence_tier: str,
    source: str,
    freshness: dict[str, Any],
    process_binding: dict[str, Any],
    limitations: list[str],
    matched_paths: list[str],
    fallback_libraries: list[str],
    contradictions: list[str],
    package: str,
    pid: int | None,
    lib_pattern: str,
    access_method: str | None,
    best_effort: bool,
) -> dict[str, Any]:
    verified = verdict == VERDICT_VERIFIED
    if verdict == VERDICT_VERIFIED:
        ok = True
        exit_code = 0
    elif verdict == VERDICT_FALLBACK:
        ok = False
        exit_code = 3
    else:
        # `unavailable`: fail non-zero in strict mode; continue cleanly in explicit best-effort mode
        # while NEVER reporting `unavailable` as `verified`.
        ok = bool(best_effort)
        exit_code = 0 if best_effort else 1

    clean_limits = [redact_text(str(item)) for item in dict.fromkeys(limitations) if str(item).strip()]
    clean_contra = [redact_text(str(item)) for item in dict.fromkeys(contradictions) if str(item).strip()]
    return {
        "schema": EVIDENCE_SCHEMA,
        "ok": ok,
        "exit_code": exit_code,
        "verified": verified,
        "best_effort": bool(best_effort),
        "claim": claim,
        "verdict": verdict,
        "evidence_tier": evidence_tier,
        "source": source,
        "freshness": freshness,
        "process_binding": process_binding,
        "limitations": clean_limits,
        "contradictions": clean_contra,
        "package": package,
        "pid": pid,
        "lib_pattern": lib_pattern,
        "access_method": access_method,
        "loaded": verdict == VERDICT_VERIFIED and claim == CLAIM_LIBRARY_LOADED,
        "matched_paths": list(matched_paths),
        "fallback_detected": verdict == VERDICT_FALLBACK or bool(fallback_libraries),
        "fallback_libraries": list(fallback_libraries),
    }


def _evaluate_observations(
    *,
    claim: str,
    package: str,
    pid: int | None,
    lib_pattern: str,
    pat_re: re.Pattern[str],
    observations: Sequence[Mapping[str, Any]],
    expected_pid: int | None,
    launch_id: str | None,
    expected_launch_id: str | None,
    now_epoch: float,
    max_age_s: float,
    access_method: str | None,
    best_effort: bool,
) -> dict[str, Any]:
    limitations: list[str] = []
    contradictions: list[str] = []
    matched_paths: list[str] = []
    fallback_libs: list[str] = []

    if not observations:
        limitations.append("no observations supplied")
        return _base_record(
            claim=claim,
            verdict=VERDICT_UNAVAILABLE,
            evidence_tier=TIER_NONE,
            source="none",
            freshness=_assess_freshness(None, now_epoch=now_epoch, max_age_s=max_age_s),
            process_binding=_assess_binding(
                package=package,
                pid=pid,
                expected_pid=expected_pid,
                launch_id=launch_id,
                expected_launch_id=expected_launch_id,
            ),
            limitations=limitations,
            matched_paths=matched_paths,
            fallback_libraries=fallback_libs,
            contradictions=contradictions,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            access_method=access_method,
            best_effort=best_effort,
        )

    sources_seen: list[str] = []
    weak_only = True
    any_denied = False
    any_stale = False
    any_unbound = False
    has_proc_maps_match = False
    has_proc_maps_fallback = False
    auth_expected_hits: list[str] = []
    auth_fallback_hits: list[str] = []
    corroboration_hits: list[str] = []
    has_loader_error = False
    freshness_candidates: list[dict[str, Any]] = []
    binding_candidates: list[dict[str, Any]] = []

    for idx, obs in enumerate(observations):
        src = str(obs.get("source") or "unknown").strip().lower()
        sources_seen.append(src)
        obs_pkg = obs.get("package")
        obs_pid = obs.get("pid") if "pid" in obs else pid
        obs_launch = obs.get("launch_id") if "launch_id" in obs else launch_id
        obs_time = obs.get("observed_at_epoch")
        obs_fresh = _assess_freshness(obs_time, now_epoch=now_epoch, max_age_s=max_age_s)
        freshness_candidates.append(obs_fresh)
        obs_bind = _assess_binding(
            package=package,
            pid=obs_pid if isinstance(obs_pid, int) and not isinstance(obs_pid, bool) else None,
            expected_pid=expected_pid if expected_pid is not None else pid,
            launch_id=str(obs_launch) if obs_launch is not None else None,
            expected_launch_id=expected_launch_id,
            obs_package=str(obs_pkg) if obs_pkg is not None else None,
        )
        binding_candidates.append(obs_bind)

        if obs.get("denied") or src in ("denied", "denial"):
            any_denied = True
            limitations.append(str(obs.get("reason") or f"observation[{idx}] denied ({src})"))
            continue

        if src in _WEAK_OBSERVATION_SOURCES:
            if src == "loader_error":
                has_loader_error = True
                limitations.append("isolated loader error does not verify or refute runtime binding")
            elif src == "staged_file":
                limitations.append("staged file presence does not prove library load or active renderer")
            elif src in ("gfx_counter", "graphics_counter"):
                limitations.append("generic graphics counters cannot identify loaded or active renderer")
            elif src == "visual_similarity":
                limitations.append("visual similarity cannot identify loaded or active renderer")
            else:
                limitations.append(f"weak observation source rejected: {src}")
            continue

        weak_only = False

        if obs_fresh["status"] == "stale":
            any_stale = True
            limitations.append(f"observation[{idx}] ({src}) is stale (age_s={obs_fresh['age_s']} > {obs_fresh['max_age_s']})")
            continue
        if obs_fresh["status"] == "unknown":
            limitations.append(f"observation[{idx}] ({src}) missing freshness timestamp")

        if not obs_bind["bound"]:
            any_unbound = True
            limitations.append(f"observation[{idx}] ({src}) process binding invalid: {obs_bind['reason']}")
            continue

        obs_renderer = obs.get("active_renderer")
        obs_paths = obs.get("mapped_paths") or obs.get("paths") or []
        if isinstance(obs_paths, str):
            obs_paths = [obs_paths]

        if src == "proc_maps":
            local_matched = [str(p) for p in obs_paths if pat_re.search(str(p))]
            local_fallback = [str(p) for p in obs_paths if is_fallback_library_path(str(p))]
            matched_paths.extend(local_matched)
            fallback_libs.extend(local_fallback)
            if local_matched and local_fallback:
                contradictions.append(
                    "proc_maps contains both expected library and fallback/vendor driver"
                )
            elif local_matched:
                has_proc_maps_match = True
                if obs_fresh["status"] == "fresh":
                    corroboration_hits.append(src)
            elif local_fallback:
                has_proc_maps_fallback = True
            continue

        if src in _AUTHORITATIVE_SOURCES:
            if not isinstance(obs_renderer, str) or not obs_renderer.strip():
                limitations.append(f"authoritative observation[{idx}] ({src}) missing active_renderer")
                continue
            rname = obs_renderer.strip()
            if pat_re.search(rname):
                auth_expected_hits.append(f"{src}:{rname}")
            else:
                auth_fallback_hits.append(f"{src}:{rname}")
                fallback_libs.append(rname)
            continue

        if src in _CORROBORATING_SOURCES:
            if obs_renderer and pat_re.search(str(obs_renderer)):
                corroboration_hits.append(src)
            elif obs_paths and any(pat_re.search(str(p)) for p in obs_paths):
                corroboration_hits.append(src)
                matched_paths.extend(str(p) for p in obs_paths if pat_re.search(str(p)))
            elif obs.get("confirms_expected") is True:
                corroboration_hits.append(src)
            elif obs_renderer:
                auth_fallback_hits.append(f"{src}:{obs_renderer}")
                fallback_libs.append(str(obs_renderer))
            continue

        limitations.append(f"unrecognized observation source: {src}")

    matched_paths = list(dict.fromkeys(matched_paths))
    fallback_libs = list(dict.fromkeys(fallback_libs))
    source_label = "+".join(dict.fromkeys(sources_seen))

    # Pick representative freshness & binding (worst-case if any invalid)
    rep_freshness = next(
        (f for f in freshness_candidates if f["status"] == "stale"),
        next(
            (f for f in freshness_candidates if f["status"] == "fresh"),
            freshness_candidates[0],
        ),
    )
    rep_binding = next(
        (b for b in binding_candidates if not b["bound"]),
        binding_candidates[0],
    )

    # Contradictory observations always fail closed to `unavailable`.
    if auth_expected_hits and auth_fallback_hits:
        contradictions.append(
            f"conflicting renderer observations: expected={auth_expected_hits} vs alternative={auth_fallback_hits}"
        )
    if has_proc_maps_match and auth_fallback_hits:
        contradictions.append(
            "proc_maps shows expected library while authoritative observation reports alternative renderer"
        )
    if has_proc_maps_fallback and auth_expected_hits:
        contradictions.append(
            "proc_maps shows fallback library while authoritative observation reports expected renderer"
        )
    if has_loader_error and (has_proc_maps_match or auth_expected_hits):
        contradictions.append("loader error conflicts with positive load/renderer observation")

    if contradictions:
        limitations.extend(contradictions)
        return _base_record(
            claim=claim,
            verdict=VERDICT_UNAVAILABLE,
            evidence_tier=TIER_OBSERVATIONAL,
            source=source_label,
            freshness=rep_freshness,
            process_binding=rep_binding,
            limitations=limitations,
            matched_paths=matched_paths,
            fallback_libraries=fallback_libs,
            contradictions=contradictions,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            access_method=access_method,
            best_effort=best_effort,
        )

    if weak_only or (any_denied and not (has_proc_maps_match or auth_expected_hits or auth_fallback_hits)):
        return _base_record(
            claim=claim,
            verdict=VERDICT_UNAVAILABLE,
            evidence_tier=TIER_NONE if any_denied else TIER_OBSERVATIONAL,
            source=source_label,
            freshness=rep_freshness,
            process_binding=rep_binding,
            limitations=limitations or ["insufficient authoritative evidence"],
            matched_paths=matched_paths,
            fallback_libraries=fallback_libs,
            contradictions=contradictions,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            access_method=access_method,
            best_effort=best_effort,
        )

    # Check stale / unbound gating: never verify on stale or unbound data
    if (any_stale or any_unbound) and not (auth_expected_hits or auth_fallback_hits or has_proc_maps_match or has_proc_maps_fallback):
        return _base_record(
            claim=claim,
            verdict=VERDICT_UNAVAILABLE,
            evidence_tier=TIER_OBSERVATIONAL,
            source=source_label,
            freshness=rep_freshness,
            process_binding=rep_binding,
            limitations=limitations or ["stale or unbound evidence"],
            matched_paths=matched_paths,
            fallback_libraries=fallback_libs,
            contradictions=contradictions,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            access_method=access_method,
            best_effort=best_effort,
        )

    if claim == CLAIM_LIBRARY_LOADED:
        if has_proc_maps_match and not any_stale and not any_unbound and rep_freshness["status"] == "fresh":
            return _base_record(
                claim=claim,
                verdict=VERDICT_VERIFIED,
                evidence_tier=TIER_PROCESS_MAPPING,
                source=source_label,
                freshness=rep_freshness,
                process_binding=rep_binding,
                limitations=limitations or ["process mapping verifies library_loaded only, not active_renderer"],
                matched_paths=matched_paths,
                fallback_libraries=fallback_libs,
                contradictions=contradictions,
                package=package,
                pid=pid,
                lib_pattern=lib_pattern,
                access_method=access_method,
                best_effort=best_effort,
            )
        if has_proc_maps_match and rep_freshness["status"] != "fresh":
            limitations.append("process mapping freshness is not verified")
            return _base_record(
                claim=claim,
                verdict=VERDICT_UNAVAILABLE,
                evidence_tier=TIER_PROCESS_MAPPING,
                source=source_label,
                freshness=rep_freshness,
                process_binding=rep_binding,
                limitations=limitations,
                matched_paths=matched_paths,
                fallback_libraries=fallback_libs,
                contradictions=contradictions,
                package=package,
                pid=pid,
                lib_pattern=lib_pattern,
                access_method=access_method,
                best_effort=best_effort,
            )
        if auth_fallback_hits:
            return _base_record(
                claim=claim,
                verdict=VERDICT_FALLBACK,
                evidence_tier=TIER_AUTHORITATIVE,
                source=source_label,
                freshness=rep_freshness,
                process_binding=rep_binding,
                limitations=limitations or ["affirmative evidence of alternative active renderer"],
                matched_paths=matched_paths,
                fallback_libraries=fallback_libs,
                contradictions=contradictions,
                package=package,
                pid=pid,
                lib_pattern=lib_pattern,
                access_method=access_method,
                best_effort=best_effort,
            )
        if has_proc_maps_fallback:
            limitations.append("expected library absent while fallback library is mapped")
            return _base_record(
                claim=claim,
                verdict=VERDICT_FALLBACK,
                evidence_tier=TIER_PROCESS_MAPPING,
                source=source_label,
                freshness=rep_freshness,
                process_binding=rep_binding,
                limitations=limitations,
                matched_paths=matched_paths,
                fallback_libraries=fallback_libs,
                contradictions=contradictions,
                package=package,
                pid=pid,
                lib_pattern=lib_pattern,
                access_method=access_method,
                best_effort=best_effort,
            )
        return _base_record(
            claim=claim,
            verdict=VERDICT_UNAVAILABLE,
            evidence_tier=TIER_NONE,
            source=source_label,
            freshness=rep_freshness,
            process_binding=rep_binding,
            limitations=limitations or ["expected library not observed in bound process"],
            matched_paths=matched_paths,
            fallback_libraries=fallback_libs,
            contradictions=contradictions,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            access_method=access_method,
            best_effort=best_effort,
        )

    # CLAIM_ACTIVE_RENDERER:
    # - `proc_maps` ALONE NEVER verifies `active_renderer`.
    # - `fallback` requires affirmative evidence of an alternative active renderer.
    # - `verified` requires authoritative evidence bound to target process & current launch,
    #   fresh, and corroborated when independent corroboration is not waived.
    if auth_fallback_hits:
        return _base_record(
            claim=claim,
            verdict=VERDICT_FALLBACK,
            evidence_tier=TIER_AUTHORITATIVE,
            source=source_label,
            freshness=rep_freshness,
            process_binding=rep_binding,
            limitations=limitations or ["affirmative evidence of alternative active renderer"],
            matched_paths=matched_paths,
            fallback_libraries=fallback_libs,
            contradictions=contradictions,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            access_method=access_method,
            best_effort=best_effort,
        )

    if auth_expected_hits:
        if expected_launch_id is None:
            limitations.append("active_renderer requires launch_id binding to current process launch")
            return _base_record(
                claim=claim,
                verdict=VERDICT_UNAVAILABLE,
                evidence_tier=TIER_AUTHORITATIVE,
                source=source_label,
                freshness=rep_freshness,
                process_binding=rep_binding,
                limitations=limitations,
                matched_paths=matched_paths,
                fallback_libraries=fallback_libs,
                contradictions=contradictions,
                package=package,
                pid=pid,
                lib_pattern=lib_pattern,
                access_method=access_method,
                best_effort=best_effort,
            )
        if rep_freshness["status"] != "fresh":
            limitations.append("active_renderer observation is not fresh")
            return _base_record(
                claim=claim,
                verdict=VERDICT_UNAVAILABLE,
                evidence_tier=TIER_AUTHORITATIVE,
                source=source_label,
                freshness=rep_freshness,
                process_binding=rep_binding,
                limitations=limitations,
                matched_paths=matched_paths,
                fallback_libraries=fallback_libs,
                contradictions=contradictions,
                package=package,
                pid=pid,
                lib_pattern=lib_pattern,
                access_method=access_method,
                best_effort=best_effort,
            )
        if not corroboration_hits:
            limitations.append("authoritative active_renderer claim lacks independent corroboration")
            return _base_record(
                claim=claim,
                verdict=VERDICT_UNAVAILABLE,
                evidence_tier=TIER_AUTHORITATIVE,
                source=source_label,
                freshness=rep_freshness,
                process_binding=rep_binding,
                limitations=limitations,
                matched_paths=matched_paths,
                fallback_libraries=fallback_libs,
                contradictions=contradictions,
                package=package,
                pid=pid,
                lib_pattern=lib_pattern,
                access_method=access_method,
                best_effort=best_effort,
            )
        return _base_record(
            claim=claim,
            verdict=VERDICT_VERIFIED,
            evidence_tier=TIER_CORROBORATED,
            source=source_label,
            freshness=rep_freshness,
            process_binding=rep_binding,
            limitations=limitations,
            matched_paths=matched_paths,
            fallback_libraries=fallback_libs,
            contradictions=contradictions,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            access_method=access_method,
            best_effort=best_effort,
        )

    if has_proc_maps_match or has_proc_maps_fallback:
        limitations.append("process mapping verifies library_loaded only, never active_renderer")
        return _base_record(
            claim=claim,
            verdict=VERDICT_UNAVAILABLE,
            evidence_tier=TIER_PROCESS_MAPPING,
            source=source_label,
            freshness=rep_freshness,
            process_binding=rep_binding,
            limitations=limitations,
            matched_paths=matched_paths,
            fallback_libraries=fallback_libs,
            contradictions=contradictions,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            access_method=access_method,
            best_effort=best_effort,
        )

    return _base_record(
        claim=claim,
        verdict=VERDICT_UNAVAILABLE,
        evidence_tier=TIER_NONE,
        source=source_label,
        freshness=rep_freshness,
        process_binding=rep_binding,
        limitations=limitations or ["no authoritative active_renderer evidence available"],
        matched_paths=matched_paths,
        fallback_libraries=fallback_libs,
        contradictions=contradictions,
        package=package,
        pid=pid,
        lib_pattern=lib_pattern,
        access_method=access_method,
        best_effort=best_effort,
    )


def evaluate_evidence(
    *,
    package: str,
    lib_pattern: str,
    claim: str = CLAIM_LIBRARY_LOADED,
    pid: int | None = None,
    expected_pid: int | None = None,
    launch_id: str | None = None,
    expected_launch_id: str | None = None,
    access_method: str | None = None,
    source: str = "proc_maps",
    matched_paths: Sequence[str] = (),
    fallback_libraries: Sequence[str] = (),
    observations: Sequence[Mapping[str, Any]] | None = None,
    denied: bool = False,
    denial_reason: str | None = None,
    observed_at_epoch: float | None = None,
    now_epoch: float | None = None,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    best_effort: bool = False,
    limitations: Sequence[str] = (),
) -> dict[str, Any]:
    """Evaluate runtime verification evidence with separate `claim`, `verdict`, and `evidence_tier`."""
    if claim not in VALID_CLAIMS:
        raise ValueError(f"unsupported claim {claim!r}; expected one of {VALID_CLAIMS}")
    now_ts = float(now_epoch) if now_epoch is not None else time.time()
    pat_re = _compile_pattern(lib_pattern)

    if observations is not None:
        return _evaluate_observations(
            claim=claim,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            pat_re=pat_re,
            observations=observations,
            expected_pid=expected_pid,
            launch_id=launch_id,
            expected_launch_id=expected_launch_id,
            now_epoch=now_ts,
            max_age_s=max_age_s,
            access_method=access_method,
            best_effort=best_effort,
        )

    eff_limits = list(limitations)
    freshness = _assess_freshness(
        observed_at_epoch if observed_at_epoch is not None else (None if denied else now_ts),
        now_epoch=now_ts,
        max_age_s=max_age_s,
    )
    binding = _assess_binding(
        package=package,
        pid=pid,
        expected_pid=expected_pid,
        launch_id=launch_id,
        expected_launch_id=expected_launch_id,
    )

    clean_matched = list(dict.fromkeys(str(p) for p in matched_paths if str(p).strip()))
    clean_fallback = list(dict.fromkeys(str(p) for p in fallback_libraries if str(p).strip()))
    contradictions: list[str] = []

    if denied or source.strip().lower() in ("denied", "denial"):
        eff_limits.append(denial_reason or "non-root maps access denied; privilege escalation disabled")
        return _base_record(
            claim=claim,
            verdict=VERDICT_UNAVAILABLE,
            evidence_tier=TIER_NONE,
            source="denied",
            freshness=freshness,
            process_binding=binding,
            limitations=eff_limits,
            matched_paths=[],
            fallback_libraries=[],
            contradictions=contradictions,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            access_method=access_method,
            best_effort=best_effort,
        )

    src_low = source.strip().lower()
    if src_low in _WEAK_OBSERVATION_SOURCES:
        eff_limits.append(f"observation source {src_low!r} cannot verify {claim}")
        return _base_record(
            claim=claim,
            verdict=VERDICT_UNAVAILABLE,
            evidence_tier=TIER_OBSERVATIONAL,
            source=src_low,
            freshness=freshness,
            process_binding=binding,
            limitations=eff_limits,
            matched_paths=clean_matched,
            fallback_libraries=clean_fallback,
            contradictions=contradictions,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            access_method=access_method,
            best_effort=best_effort,
        )

    if not binding["bound"]:
        eff_limits.append(f"process binding invalid: {binding['reason']}")
        return _base_record(
            claim=claim,
            verdict=VERDICT_UNAVAILABLE,
            evidence_tier=TIER_PROCESS_MAPPING if src_low == "proc_maps" else TIER_NONE,
            source=src_low,
            freshness=freshness,
            process_binding=binding,
            limitations=eff_limits,
            matched_paths=clean_matched,
            fallback_libraries=clean_fallback,
            contradictions=contradictions,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            access_method=access_method,
            best_effort=best_effort,
        )

    if freshness["status"] != "fresh":
        eff_limits.append(f"observation freshness is {freshness['status']} (max_age_s={freshness['max_age_s']})")
        return _base_record(
            claim=claim,
            verdict=VERDICT_UNAVAILABLE,
            evidence_tier=TIER_PROCESS_MAPPING if src_low == "proc_maps" else TIER_OBSERVATIONAL,
            source=src_low,
            freshness=freshness,
            process_binding=binding,
            limitations=eff_limits,
            matched_paths=clean_matched,
            fallback_libraries=clean_fallback,
            contradictions=contradictions,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            access_method=access_method,
            best_effort=best_effort,
        )

    if src_low == "proc_maps":
        if claim == CLAIM_ACTIVE_RENDERER:
            eff_limits.append("process mapping verifies library_loaded only, never active_renderer")
            return _base_record(
                claim=claim,
                verdict=VERDICT_UNAVAILABLE,
                evidence_tier=TIER_PROCESS_MAPPING,
                source="proc_maps",
                freshness=freshness,
                process_binding=binding,
                limitations=eff_limits,
                matched_paths=clean_matched,
                fallback_libraries=clean_fallback,
                contradictions=contradictions,
                package=package,
                pid=pid,
                lib_pattern=lib_pattern,
                access_method=access_method,
                best_effort=best_effort,
            )

        if clean_matched and clean_fallback:
            contradictions.append(
                "proc_maps contains both expected library and fallback/vendor driver"
            )
            eff_limits.extend(contradictions)
            return _base_record(
                claim=claim,
                verdict=VERDICT_UNAVAILABLE,
                evidence_tier=TIER_PROCESS_MAPPING,
                source="proc_maps",
                freshness=freshness,
                process_binding=binding,
                limitations=eff_limits,
                matched_paths=clean_matched,
                fallback_libraries=clean_fallback,
                contradictions=contradictions,
                package=package,
                pid=pid,
                lib_pattern=lib_pattern,
                access_method=access_method,
                best_effort=best_effort,
            )

        if clean_matched:
            eff_limits.append("process mapping verifies library_loaded only, not active_renderer")
            return _base_record(
                claim=claim,
                verdict=VERDICT_VERIFIED,
                evidence_tier=TIER_PROCESS_MAPPING,
                source="proc_maps",
                freshness=freshness,
                process_binding=binding,
                limitations=eff_limits,
                matched_paths=clean_matched,
                fallback_libraries=clean_fallback,
                contradictions=contradictions,
                package=package,
                pid=pid,
                lib_pattern=lib_pattern,
                access_method=access_method,
                best_effort=best_effort,
            )

        if clean_fallback:
            eff_limits.append("expected library absent while fallback library is mapped")
            return _base_record(
                claim=claim,
                verdict=VERDICT_FALLBACK,
                evidence_tier=TIER_PROCESS_MAPPING,
                source="proc_maps",
                freshness=freshness,
                process_binding=binding,
                limitations=eff_limits,
                matched_paths=clean_matched,
                fallback_libraries=clean_fallback,
                contradictions=contradictions,
                package=package,
                pid=pid,
                lib_pattern=lib_pattern,
                access_method=access_method,
                best_effort=best_effort,
            )

        eff_limits.append("expected library not mapped in current process")
        return _base_record(
            claim=claim,
            verdict=VERDICT_UNAVAILABLE,
            evidence_tier=TIER_PROCESS_MAPPING,
            source="proc_maps",
            freshness=freshness,
            process_binding=binding,
            limitations=eff_limits,
            matched_paths=clean_matched,
            fallback_libraries=clean_fallback,
            contradictions=contradictions,
            package=package,
            pid=pid,
            lib_pattern=lib_pattern,
            access_method=access_method,
            best_effort=best_effort,
        )

    eff_limits.append(f"unrecognized or non-authoritative evidence source: {src_low}")
    return _base_record(
        claim=claim,
        verdict=VERDICT_UNAVAILABLE,
        evidence_tier=TIER_NONE,
        source=src_low,
        freshness=freshness,
        process_binding=binding,
        limitations=eff_limits,
        matched_paths=clean_matched,
        fallback_libraries=clean_fallback,
        contradictions=contradictions,
        package=package,
        pid=pid,
        lib_pattern=lib_pattern,
        access_method=access_method,
        best_effort=best_effort,
    )


STRATIFIED_COMPARISON_SCHEMA = "phonelab.stratified-comparison.v1"

BASELINE_VARIANT = "A"
CANDIDATE_VARIANT = "B"
LOWER_IS_BETTER = "lower_is_better"
HIGHER_IS_BETTER = "higher_is_better"
VALID_METRIC_DIRECTIONS: tuple[str, ...] = (LOWER_IS_BETTER, HIGHER_IS_BETTER)

# Block labels that must never vary inside one stratum, even when a policy omits them.
_KNOWN_STRATA_KEYS: tuple[str, ...] = ("regime", "cooling_state")
# The only two disjoint adjacent opposite-treatment pairs in both ABBA and BAAB.
_PAIR_SLOTS: tuple[tuple[int, int], ...] = ((0, 1), (2, 3))


def _require_int(name: str, value: Any, minimum: int | None = None) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")


@dataclass(frozen=True)
class ComparisonPolicy:
    """Caller-supplied release profile for `evaluate_comparison`; no field has a default.

    `min_blocks` and `min_pairs` apply to each stratum separately. `sentinel_bounds`
    maps a slot metric name to a strict upper bound on its relative slowdown, so
    sentinel metrics must be costs (time, energy) where lower is better.
    """

    policy_version: str
    min_blocks: int
    min_pairs: int
    strata_keys: Sequence[str]
    bootstrap_seed: int
    bootstrap_iters: int
    ci_level: float
    metric_direction: str
    sentinel_bounds: Mapping[str, float]

    def __post_init__(self) -> None:
        if not isinstance(self.policy_version, str) or not self.policy_version.strip():
            raise ValueError("policy_version must be a non-empty string")
        # A policy may tighten the default two-block guard, never loosen it.
        _require_int("min_blocks", self.min_blocks, 2)
        _require_int("min_pairs", self.min_pairs, 1)
        _require_int("bootstrap_seed", self.bootstrap_seed)
        _require_int("bootstrap_iters", self.bootstrap_iters, 1)

        level = _coerce_epoch(self.ci_level)
        if level is None or not 0.0 < level < 1.0:
            raise ValueError(f"ci_level must be between 0 and 1, got {self.ci_level!r}")
        # With less than one expected resample per tail the interval is falsely narrow.
        if self.bootstrap_iters * (1.0 - level) / 2.0 < 1.0 - 1e-9:
            raise ValueError(f"bootstrap_iters={self.bootstrap_iters} cannot resolve a {level} interval")

        if self.metric_direction not in VALID_METRIC_DIRECTIONS:
            raise ValueError(
                f"metric_direction must be one of {VALID_METRIC_DIRECTIONS}, got {self.metric_direction!r}"
            )

        if isinstance(self.strata_keys, str):
            raise ValueError("strata_keys must be a sequence of names, not a string")
        keys = tuple(self.strata_keys)
        if not keys or any(not isinstance(k, str) or not k.strip() for k in keys) or len(set(keys)) != len(keys):
            raise ValueError(f"strata_keys must be unique non-empty names, got {keys!r}")
        object.__setattr__(self, "strata_keys", keys)

        if not isinstance(self.sentinel_bounds, Mapping):
            raise ValueError("sentinel_bounds must map sentinel names to bounds")
        bounds: dict[str, float] = {}
        for name, raw_bound in self.sentinel_bounds.items():
            bound = _coerce_epoch(raw_bound)
            if not isinstance(name, str) or not name.strip() or bound is None:
                raise ValueError(f"sentinel bound must be a named finite number, got {name!r}: {raw_bound!r}")
            bounds[name] = bound
        object.__setattr__(self, "sentinel_bounds", MappingProxyType(bounds))

    def as_dict(self) -> dict[str, Any]:
        return {
            "policy_version": self.policy_version,
            "min_blocks": self.min_blocks,
            "min_pairs": self.min_pairs,
            "strata_keys": list(self.strata_keys),
            "bootstrap_seed": self.bootstrap_seed,
            "bootstrap_iters": self.bootstrap_iters,
            "ci_level": self.ci_level,
            "metric_direction": self.metric_direction,
            "sentinel_bounds": dict(self.sentinel_bounds),
        }


def _slot_metric(slot: Mapping[str, Any], name: str) -> float | None:
    value = (slot.get("metrics") or {}).get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _relative_effect(baseline: float, candidate: float) -> float:
    """Return `candidate/baseline - 1`, or NaN when that ratio is not meaningful."""
    if not (math.isfinite(baseline) and math.isfinite(candidate)) or baseline <= 0 or candidate < 0:
        return math.nan
    # Not `candidate / baseline - 1`: its rounding can land just below an exactly met bound.
    return (candidate - baseline) / baseline


def _block_pairs(slots: Sequence[Mapping[str, Any]], metric: str) -> list[dict[str, Any]]:
    """Build the two frozen pairs of one validated block, always candidate against baseline."""
    pairs: list[dict[str, Any]] = []
    for first, second in _PAIR_SLOTS:
        base_idx, cand_idx = (first, second) if slots[first]["variant"] == BASELINE_VARIANT else (second, first)
        baseline = _slot_metric(slots[base_idx], metric)
        candidate = _slot_metric(slots[cand_idx], metric)
        if baseline is None or candidate is None:
            raise ValueError(f"slot is missing metric {metric!r}")
        pairs.append(
            {
                "baseline_slot": base_idx,
                "candidate_slot": cand_idx,
                "baseline": baseline,
                "candidate": candidate,
                "delta": candidate - baseline,
                "relative_effect": _relative_effect(baseline, candidate),
            }
        )
    return pairs


def _percentile(ordered: Sequence[float], q: float) -> float:
    """Linearly interpolated percentile of an already sorted, non-empty sequence."""
    pos = (len(ordered) - 1) * q
    low = math.floor(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def _bootstrap_summary(
    block_effects: Sequence[Sequence[float]],
    policy: ComparisonPolicy,
) -> dict[str, Any] | None:
    """Summarize pair effects with a whole-block bootstrap CI; None when anything is non-finite."""
    effects = [effect for block in block_effects for effect in block]
    if not effects or not all(math.isfinite(effect) for effect in effects):
        return None
    rng = random.Random(policy.bootstrap_seed)
    medians = sorted(
        statistics.median([effect for block in rng.choices(block_effects, k=len(block_effects)) for effect in block])
        for _ in range(policy.bootstrap_iters)
    )
    tail = (1.0 - policy.ci_level) / 2.0
    summary = {
        "median": statistics.median(effects),
        "mean": sum(effects) / len(effects),
        "p95": _percentile(sorted(effects), 0.95),
        "ci_lower": _percentile(medians, tail),
        "ci_upper": _percentile(medians, 1.0 - tail),
    }
    if not all(math.isfinite(value) for value in summary.values()):
        return None
    return {**summary, "ci_level": policy.ci_level, "ci_statistic": "median", "pair_count": len(effects)}


def _evaluate_sentinel(
    name: str,
    bound: float,
    blocks: Sequence[Sequence[Mapping[str, Any]]],
    policy: ComparisonPolicy,
) -> dict[str, Any]:
    present = [_slot_metric(slot, name) is not None for slots in blocks for slot in slots]
    summary = None
    if not any(present):
        reason = "missing_sentinel"
    elif not all(present):
        reason = "incomplete_sentinel"
    else:
        summary = _bootstrap_summary(
            [[pair["relative_effect"] for pair in _block_pairs(slots, name)] for slots in blocks],
            policy,
        )
        if summary is None:
            reason = "undefined_ci"
        elif not summary["ci_upper"] < bound:
            reason = "ci_upper_not_below_bound"
        else:
            reason = None
    return {"passed": reason is None, "reason": reason, "bound": bound, "summary": summary}


def _block_label(
    block: Mapping[str, Any],
    slots: Sequence[Mapping[str, Any]],
    key: str,
) -> tuple[str | None, str | None]:
    """Resolve one stratum label from a block and its slots as `(label, exclusion_reason)`."""
    own = block.get(key)
    labels = [own] if own is not None else []
    labels += [slot.get(key, own) for slot in slots]
    named = {label.strip() for label in labels if isinstance(label, str) and label.strip()}
    if len(named) > 1:
        return None, f"stratum_mismatch:{key}"
    if not named or any(not isinstance(label, str) or not label.strip() for label in labels):
        return None, f"missing_stratum:{key}"
    return named.pop(), None


def _block_structure_error(block: Mapping[str, Any], slots: Sequence[Mapping[str, Any]]) -> str | None:
    from .receipts import VALID_ABBA_PATTERNS

    block_index = block.get("block_index")
    if isinstance(block_index, bool) or not isinstance(block_index, int):
        return "missing_block_index"
    pattern = block.get("pattern")
    if pattern not in VALID_ABBA_PATTERNS:
        return f"invalid_pattern:{pattern}"
    if len(slots) != len(pattern):
        return f"incomplete_block:{len(slots)}_of_{len(pattern)}_slots"
    if any(slot.get("slot_index", idx) != idx for idx, slot in enumerate(slots)):
        return "slot_order_mismatch"
    if any(slot.get("variant") != variant for slot, variant in zip(slots, pattern)):
        return "variant_pattern_mismatch"
    return None


def _ci_winner(summary: Mapping[str, Any], direction: str) -> str | None:
    if summary["ci_lower"] <= 0 <= summary["ci_upper"]:
        return None
    candidate_is_lower = summary["ci_upper"] < 0
    return "candidate" if candidate_is_lower == (direction == LOWER_IS_BETTER) else "baseline"


def _evaluate_stratum(
    labels: Mapping[str, str],
    members: Mapping[str, Any],
    *,
    metric: str,
    policy: ComparisonPolicy,
) -> dict[str, Any]:
    eligible = sorted(members["eligible"], key=lambda item: item[0])
    pairs = [
        {"block_index": block_index, **pair}
        for block_index, slots in eligible
        for pair in _block_pairs(slots, metric)
    ]
    shortfalls: list[dict[str, Any]] = []
    if len(eligible) < policy.min_blocks:
        shortfalls.append(
            {"reason": "insufficient_blocks", "required": policy.min_blocks, "actual": len(eligible)}
        )
    if len(pairs) < policy.min_pairs:
        shortfalls.append({"reason": "insufficient_pairs", "required": policy.min_pairs, "actual": len(pairs)})
    for key, seen in members["undeclared"].items():
        if len(seen) > 1:
            shortfalls.append({"reason": f"undeclared_stratum_mix:{key}", "required": 1, "actual": len(seen)})

    summary = None
    sentinels: dict[str, dict[str, Any]] = {}
    if not shortfalls:
        effects = [pair["relative_effect"] for pair in pairs]
        block_effects = [effects[idx : idx + len(_PAIR_SLOTS)] for idx in range(0, len(effects), len(_PAIR_SLOTS))]
        summary = _bootstrap_summary(block_effects, policy)
        if summary is None:
            shortfalls.append({"reason": "undefined_ci", "required": None, "actual": None})
        else:
            sign = 1 if policy.metric_direction == HIGHER_IS_BETTER else -1
            summary["win_count"] = sum(1 for effect in effects if sign * effect > 0)
            blocks = [slots for _, slots in eligible]
            sentinels = {
                name: _evaluate_sentinel(name, bound, blocks, policy)
                for name, bound in policy.sentinel_bounds.items()
            }
    return {
        "strata": dict(labels),
        "status": "insufficient_data" if shortfalls else "ok",
        "observed_block_count": members["observed"],
        "eligible_block_count": len(eligible),
        "pair_count": len(pairs),
        "shortfalls": shortfalls,
        "pairs": pairs,
        "summary": summary,
        "sentinels": sentinels,
        "winner": None,
    }


def _sentinel_gate(strata: Sequence[Mapping[str, Any]], policy: ComparisonPolicy, *, sufficient: bool) -> dict[str, Any]:
    failures = [
        {"strata": stratum["strata"], "sentinel": name, "reason": result["reason"]}
        for stratum in strata
        for name, result in stratum["sentinels"].items()
        if not result["passed"]
    ]
    if not policy.sentinel_bounds:
        status = "not_declared"
    elif not sufficient:
        status = "insufficient_data"
    else:
        status = "fail" if failures else "pass"
    return {"status": status, "passed": status == "pass", "failures": failures}


def evaluate_comparison(
    blocks: Sequence[Mapping[str, Any]],
    *,
    metric: str = "duration_s",
    policy: ComparisonPolicy | None = None,
    gate_spec: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare variant B (candidate) with variant A (baseline) over ABBA/BAAB blocks.

    Without a `policy` this is exactly `receipts.evaluate_abba_blocks`. With one, each
    stratum is evaluated alone and never pooled: `status` is `ok` only when every
    observed stratum meets the policy minimums, and `winner` is set only when every
    stratum agrees and no declared sentinel fails. A stratum with no blocks at all
    cannot be detected here, so callers must check that `strata` covers their plan.
    """
    # Imported here because `receipts` imports this module.
    from .receipts import _check_slot_gates, _scrub_paths, evaluate_abba_blocks

    if policy is None:
        return evaluate_abba_blocks(blocks, metric=metric, gate_spec=gate_spec)

    eff_gates = dict(gate_spec or {"require_clean_faults": True})
    undeclared_keys = [key for key in _KNOWN_STRATA_KEYS if key not in policy.strata_keys]
    exclusions: list[dict[str, Any]] = []
    raw_samples: list[dict[str, Any]] = []
    grouped: dict[tuple[str, ...], dict[str, Any]] = {}
    seen_blocks: set[tuple[tuple[str, ...], int]] = set()

    for block in blocks:
        block_index = block.get("block_index")
        slots = list(block.get("slots") or ())
        resolved = {key: _block_label(block, slots, key) for key in (*policy.strata_keys, *undeclared_keys)}
        labels = {key: resolved[key][0] for key in policy.strata_keys}

        def exclude(reason: str, slot_index: int | None = None, variant: Any = None) -> None:
            exclusions.append(
                {
                    "block_index": block_index,
                    "slot_index": slot_index,
                    "variant": variant,
                    "strata": labels,
                    "reason": reason,
                }
            )

        for idx, slot in enumerate(slots):
            raw_samples.append(
                {
                    "block_index": block_index,
                    "slot_index": slot.get("slot_index", idx),
                    "pattern": block.get("pattern"),
                    "variant": slot.get("variant"),
                    "strata": labels,
                    "value": (slot.get("metrics") or {}).get(metric),
                    "metrics": dict(slot.get("metrics") or {}),
                    "vitals": slot.get("vitals"),
                    "faults": slot.get("faults"),
                }
            )

        label_errors = [
            error
            for key, (_, error) in resolved.items()
            if error and (key in policy.strata_keys or error.startswith("stratum_mismatch"))
        ]
        if label_errors:
            for error in label_errors:
                exclude(error)
            continue

        stratum_key = tuple(str(labels[key]) for key in policy.strata_keys)
        members = grouped.setdefault(
            stratum_key,
            {"observed": 0, "eligible": [], "undeclared": {key: set() for key in undeclared_keys}},
        )
        members["observed"] += 1

        structure_error = _block_structure_error(block, slots)
        if structure_error:
            exclude(structure_error)
            continue
        if (stratum_key, block_index) in seen_blocks:
            exclude("duplicate_block_index")
            continue
        seen_blocks.add((stratum_key, block_index))

        slot_failed = False
        for idx, slot in enumerate(slots):
            passed, reason = _check_slot_gates(slot, metric=metric, gate_spec=eff_gates)
            if not passed:
                slot_failed = True
                exclude(reason or "gate_failed", idx, slot.get("variant"))
        if slot_failed:
            exclude("incomplete_block")
            continue
        if not all(math.isfinite(pair["relative_effect"]) for pair in _block_pairs(slots, metric)):
            exclude(f"undefined_relative_effect:{metric}")
            continue

        members["eligible"].append((block_index, slots))
        for key in undeclared_keys:
            members["undeclared"][key].add(resolved[key][0])

    strata = [
        _evaluate_stratum(dict(zip(policy.strata_keys, key)), grouped[key], metric=metric, policy=policy)
        for key in sorted(grouped)
    ]
    sufficient = bool(strata) and all(stratum["status"] == "ok" for stratum in strata)
    gate = _sentinel_gate(strata, policy, sufficient=sufficient)

    winner = None
    if sufficient and gate["status"] != "fail":
        for stratum in strata:
            stratum["winner"] = _ci_winner(stratum["summary"], policy.metric_direction)
        winners = {stratum["winner"] for stratum in strata}
        winner = winners.pop() if len(winners) == 1 else None

    if sufficient:
        reason = None
    elif not strata:
        reason = "no block has a resolvable stratum"
    else:
        short = sum(1 for stratum in strata if stratum["status"] != "ok")
        reason = f"{short} of {len(strata)} strata do not meet the policy; see each stratum's shortfalls"

    return _scrub_paths(
        {
            "schema": STRATIFIED_COMPARISON_SCHEMA,
            "status": "ok" if sufficient else "insufficient_data",
            "confidence_available": sufficient,
            "reason": reason,
            "metric": metric,
            "effect": {
                "definition": "candidate/baseline - 1",
                "baseline_variant": BASELINE_VARIANT,
                "candidate_variant": CANDIDATE_VARIANT,
            },
            "policy": policy.as_dict(),
            "gate_spec": eff_gates,
            "strata": strata,
            "sentinel_gate": gate,
            "winner": winner,
            "exclusions": exclusions,
            "raw_samples": raw_samples,
        }
    )
