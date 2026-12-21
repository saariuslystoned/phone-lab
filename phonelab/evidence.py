"""Non-root runtime verification evidence model (D11).

Separates `claim`, `verdict`, and `evidence_tier` so process-mapping checks
can never masquerade as active-renderer proof, and denial/stale/contradictory
or low-tier observations always fail closed to `unavailable`.
"""
from __future__ import annotations

import re
import time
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
