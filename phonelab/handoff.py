"""Structured exit-20 owner handoffs (D10) and 8-class failure taxonomy with bounded retry policy."""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

from .adb import redact_text

OWNER_HANDOFF_EXIT_CODE = 20
HANDOFF_SCHEMA = "phonelab.owner-handoff.v1"
FAILURE_OUTCOME_SCHEMA = "phonelab.failure-outcome.v1"
MAX_CONFIRMATION_ATTEMPTS = 1

WAIT_UNLOCK = "WAIT_UNLOCK"
WAIT_AUTH = "WAIT_AUTH"
WAIT_USB_REPLUG = "WAIT_USB_REPLUG"
WAIT_RSA = "WAIT_RSA"
WAIT_SETUP_WIZARD = "WAIT_SETUP_WIZARD"
WAIT_RESTORE = "WAIT_RESTORE"

VALID_HANDOFF_CODES: tuple[str, ...] = (
    WAIT_UNLOCK,
    WAIT_AUTH,
    WAIT_USB_REPLUG,
    WAIT_RSA,
    WAIT_SETUP_WIZARD,
    WAIT_RESTORE,
)
_VALID_CODE_SET = frozenset(VALID_HANDOFF_CODES)

FAILURE_BOOT_READINESS = "boot_readiness"
FAILURE_APP_EXIT = "app_exit"
FAILURE_HARNESS_CONFIG_ERROR = "harness_config_error"
FAILURE_CAPTURE_FAILURE = "capture_failure"
FAILURE_TRANSPORT_LOSS = "transport_loss"
FAILURE_THERMAL_STOP = "thermal_stop"
FAILURE_OWNER_INTERRUPTION = "owner_interruption"
FAILURE_SUSPECTED_DRIVER_FAULT = "suspected_driver_fault"

FAILURE_CLASSES: tuple[str, ...] = (
    FAILURE_BOOT_READINESS,
    FAILURE_APP_EXIT,
    FAILURE_HARNESS_CONFIG_ERROR,
    FAILURE_CAPTURE_FAILURE,
    FAILURE_TRANSPORT_LOSS,
    FAILURE_THERMAL_STOP,
    FAILURE_OWNER_INTERRUPTION,
    FAILURE_SUSPECTED_DRIVER_FAULT,
)
FAILURE_CLASS_SET: frozenset[str] = frozenset(FAILURE_CLASSES)


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded per-class retry, authorization, and causation policy."""

    failure_class: str
    retryable: bool
    max_retries: int
    backoff_s: float = 0.0
    requires_owner_auth: bool = False
    driver_causation_allowed: bool = False
    default_exit_code: int = 1
    default_handoff_code: str | None = None
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "failure_class": self.failure_class,
            "retryable": self.retryable,
            "max_retries": self.max_retries,
            "backoff_s": self.backoff_s,
            "requires_owner_auth": self.requires_owner_auth,
            "driver_causation_allowed": self.driver_causation_allowed,
            "default_exit_code": self.default_exit_code,
            "default_handoff_code": self.default_handoff_code,
            "summary": self.summary,
        }


FAILURE_RETRY_POLICIES: Mapping[str, RetryPolicy] = MappingProxyType(
    {
        FAILURE_BOOT_READINESS: RetryPolicy(
            failure_class=FAILURE_BOOT_READINESS,
            retryable=True,
            max_retries=1,
            backoff_s=5.0,
            requires_owner_auth=False,
            driver_causation_allowed=False,
            default_exit_code=1,
            default_handoff_code=None,
            summary="Target app or workload did not reach ready state before deadline; bounded single retry allowed without attributing driver fault.",
        ),
        FAILURE_APP_EXIT: RetryPolicy(
            failure_class=FAILURE_APP_EXIT,
            retryable=True,
            max_retries=1,
            backoff_s=2.0,
            requires_owner_auth=False,
            driver_causation_allowed=False,
            default_exit_code=1,
            default_handoff_code=None,
            summary="Target app exited unexpectedly without corroborating driver fault evidence; bounded single retry allowed.",
        ),
        FAILURE_HARNESS_CONFIG_ERROR: RetryPolicy(
            failure_class=FAILURE_HARNESS_CONFIG_ERROR,
            retryable=False,
            max_retries=0,
            backoff_s=0.0,
            requires_owner_auth=False,
            driver_causation_allowed=False,
            default_exit_code=2,
            default_handoff_code=None,
            summary="Invalid harness configuration, selector conflict, or missing prerequisite; fix configuration before re-running.",
        ),
        FAILURE_CAPTURE_FAILURE: RetryPolicy(
            failure_class=FAILURE_CAPTURE_FAILURE,
            retryable=True,
            max_retries=1,
            backoff_s=1.0,
            requires_owner_auth=False,
            driver_causation_allowed=False,
            default_exit_code=1,
            default_handoff_code=None,
            summary="Still capture, screen recording, or media probe failed; bounded single retry allowed.",
        ),
        FAILURE_TRANSPORT_LOSS: RetryPolicy(
            failure_class=FAILURE_TRANSPORT_LOSS,
            retryable=False,
            max_retries=0,
            backoff_s=0.0,
            requires_owner_auth=False,
            driver_causation_allowed=False,
            default_exit_code=OWNER_HANDOFF_EXIT_CODE,
            default_handoff_code=WAIT_USB_REPLUG,
            summary="ADB device transport dropped or became unreachable; do not blindly retry until physical/transport link is restored.",
        ),
        FAILURE_THERMAL_STOP: RetryPolicy(
            failure_class=FAILURE_THERMAL_STOP,
            retryable=False,
            max_retries=0,
            backoff_s=0.0,
            requires_owner_auth=False,
            driver_causation_allowed=False,
            default_exit_code=4,
            default_handoff_code=None,
            summary="Run stopped by thermal or power safety gate; wait for cooldown before starting a new run.",
        ),
        FAILURE_OWNER_INTERRUPTION: RetryPolicy(
            failure_class=FAILURE_OWNER_INTERRUPTION,
            retryable=False,
            max_retries=0,
            backoff_s=0.0,
            requires_owner_auth=True,
            driver_causation_allowed=False,
            default_exit_code=OWNER_HANDOFF_EXIT_CODE,
            default_handoff_code=WAIT_UNLOCK,
            summary="Owner activity, lock/auth prompt, active call, or notification shade interrupted automation; hand off to owner (exit 20).",
        ),
        FAILURE_SUSPECTED_DRIVER_FAULT: RetryPolicy(
            failure_class=FAILURE_SUSPECTED_DRIVER_FAULT,
            retryable=False,
            max_retries=0,
            backoff_s=0.0,
            requires_owner_auth=False,
            driver_causation_allowed=True,
            default_exit_code=3,
            default_handoff_code=None,
            summary="Corroborated GPU/driver fault or wedge observed; do not auto-retry and preserve fault evidence.",
        ),
    }
)

DEFAULT_HANDOFF_EXPLANATIONS: dict[str, str] = {
    WAIT_UNLOCK: "Device screen is locked; human unlock is required before continuing.",
    WAIT_AUTH: "Device requires human authentication (biometric, PIN, passcode, or account prompt).",
    WAIT_USB_REPLUG: "Device transport is offline or disconnected; physical USB replug is required.",
    WAIT_RSA: "ADB RSA host-key authorization prompt is pending human acceptance on the device.",
    WAIT_SETUP_WIZARD: "Device setup wizard is blocking automation; complete setup on the device.",
    WAIT_RESTORE: (
        "Session journal recovery is uncertain or incomplete; journal is retained and automation "
        "is blocked until recovery can be safely confirmed."
    ),
}


class OwnerHandoff(Exception):
    """Structured owner handoff exception mapped to CLI exit code 20."""

    exit_code = OWNER_HANDOFF_EXIT_CODE

    def __init__(
        self,
        code: str,
        *,
        device: str = "unknown",
        explanation: str | None = None,
        resume_instruction: str | None = None,
        details: Mapping[str, Any] | None = None,
        attempts_used: int = 0,
        secrets: tuple[str, ...] | list[str] = (),
    ) -> None:
        norm_code = str(code).strip().upper()
        if norm_code not in _VALID_CODE_SET:
            raise ValueError(
                f"invalid handoff code {code!r}; expected one of {', '.join(VALID_HANDOFF_CODES)}"
            )
        sec = tuple(str(s) for s in secrets if s)
        safe_device = redact_text(str(device or "unknown").strip(), sec) or "unknown"
        eff_explanation = redact_text(
            (explanation or DEFAULT_HANDOFF_EXPLANATIONS[norm_code]).strip(), sec
        )
        eff_resume = redact_text(
            (
                resume_instruction
                or _default_resume_instruction(norm_code, safe_device)
            ).strip(),
            sec,
        )
        bounded_attempts = min(max(0, int(attempts_used)), MAX_CONFIRMATION_ATTEMPTS)
        super().__init__(f"{norm_code} ({safe_device}): {eff_explanation}")
        self.code = norm_code
        self.device = safe_device
        self.explanation = eff_explanation
        self.resume_instruction = eff_resume
        self.attempts_used = bounded_attempts
        self.details = dict(details) if details is not None else {}
        self._secrets = sec

    def to_payload(self, *, command: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "schema": HANDOFF_SCHEMA,
            "exit_code": OWNER_HANDOFF_EXIT_CODE,
            "handoff_code": self.code,
            "reason": self.code.lower(),
            "device": self.device,
            "explanation": self.explanation,
            "resume_instruction": self.resume_instruction,
            "next_action": self.resume_instruction,
            "retryable": False,
            "requires_human": True,
            "attempts_used": self.attempts_used,
            "max_confirmation_attempts": MAX_CONFIRMATION_ATTEMPTS,
        }
        if command:
            payload["command"] = command
        if self.details:
            payload["details"] = _redact_obj(self.details, self._secrets)
        return payload

    def format_text(self) -> str:
        lines = [
            f"handoff: {self.code} (exit {OWNER_HANDOFF_EXIT_CODE})",
            f"device: {self.device}",
            f"reason: {self.explanation}",
            f"resume: {self.resume_instruction}",
        ]
        return "\n".join(lines)


def _default_resume_instruction(code: str, device: str) -> str:
    if code == WAIT_RESTORE:
        return (
            f"Reconnect device '{device}' if needed, then run "
            f"`phonelab lock reconcile --device-key {device} --owner <owner> --reason \"verified state\"` "
            f"or `phonelab lock release --device-key {device} --owner <owner>`."
        )
    if code == WAIT_USB_REPLUG:
        return (
            f"Physically replug device '{device}', confirm it appears in `phonelab devices`, "
            f"then re-run the command."
        )
    if code == WAIT_RSA:
        return (
            f"Accept the USB debugging RSA prompt on device '{device}', "
            f"verify with `phonelab devices`, then re-run the command."
        )
    if code == WAIT_SETUP_WIZARD:
        return (
            f"Complete the setup wizard on device '{device}', then re-run the command."
        )
    if code == WAIT_AUTH:
        return (
            f"Complete authentication on device '{device}', then re-run the command."
        )
    return (
        f"Unlock device '{device}', then re-run the command."
    )


def _redact_obj(value: Any, secrets: Sequence[str] = ()) -> Any:
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, (list, tuple)):
        return [_redact_obj(item, secrets) for item in value]
    if isinstance(value, Mapping):
        return {str(k): _redact_obj(v, secrets) for k, v in value.items()}
    return value


def confirm_once_or_handoff(
    probe: Callable[[], bool],
    *,
    code: str,
    device: str,
    explanation: str | None = None,
    resume_instruction: str | None = None,
    details: Mapping[str, Any] | None = None,
    max_attempts: int = MAX_CONFIRMATION_ATTEMPTS,
) -> int:
    """Run at most 1 bounded confirmation attempt; raise `OwnerHandoff` (exit 20) if unresolved.

    Never loops, never sleeps indefinitely, and never spawns a background retry service.
    Returns the number of confirmation attempts consumed when `probe()` returns truthy.
    """
    cap = min(max(0, int(max_attempts)), MAX_CONFIRMATION_ATTEMPTS)
    attempts = 0
    while attempts < cap:
        attempts += 1
        try:
            if bool(probe()):
                return attempts
        except OwnerHandoff:
            raise
        except Exception as exc:
            err_details = dict(details) if details else {}
            err_details["probe_error"] = redact_text(str(exc))[:200]
            raise OwnerHandoff(
                code,
                device=device,
                explanation=explanation,
                resume_instruction=resume_instruction,
                details=err_details,
                attempts_used=attempts,
            ) from None
    raise OwnerHandoff(
        code,
        device=device,
        explanation=explanation,
        resume_instruction=resume_instruction,
        details=details,
        attempts_used=attempts,
    )


def handoff_for_adb_state(
    state: str,
    *,
    device: str,
    explanation: str | None = None,
    resume_instruction: str | None = None,
) -> OwnerHandoff:
    """Map an ADB transport/onboarding state string to its canonical exit-20 handoff."""
    norm = (state or "").strip().casefold()
    if norm in ("unauthorized", "rsa", "rsa_pending"):
        code = WAIT_RSA
    elif norm in ("offline", "disconnected", "missing", "no_device", "usb_replug"):
        code = WAIT_USB_REPLUG
    elif norm in ("locked", "keyguard", "unlock"):
        code = WAIT_UNLOCK
    elif norm in ("auth", "auth_required", "biometric", "pin"):
        code = WAIT_AUTH
    elif norm in ("setup_wizard", "unprovisioned", "wizard"):
        code = WAIT_SETUP_WIZARD
    else:
        code = WAIT_RESTORE
    return OwnerHandoff(
        code,
        device=device,
        explanation=explanation,
        resume_instruction=resume_instruction,
    )


def get_failure_retry_policy(failure_class: str) -> RetryPolicy:
    """Return the canonical `RetryPolicy` for one of the 8 closed failure classes."""
    if not isinstance(failure_class, str) or failure_class not in FAILURE_CLASS_SET:
        raise ValueError(
            f"unknown failure_class {failure_class!r}; expected one of {', '.join(FAILURE_CLASSES)}"
        )
    return FAILURE_RETRY_POLICIES[failure_class]


def classify_failure_outcome(
    failure_class: str,
    *,
    reason: str = "",
    summary: str | None = None,
    exit_code: int | None = None,
    handoff_code: str | None = None,
    retry_attempt: int = 0,
    stage: str | None = None,
    details: Mapping[str, Any] | None = None,
    secrets: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a deterministic, JSON-serializable `phonelab.failure-outcome.v1` classification record."""
    policy = get_failure_retry_policy(failure_class)
    if isinstance(retry_attempt, bool) or not isinstance(retry_attempt, int) or retry_attempt < 0:
        raise ValueError(f"retry_attempt must be a non-negative integer, got {retry_attempt!r}")

    if exit_code is not None:
        if isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code < 0:
            raise ValueError(f"exit_code must be a non-negative integer, got {exit_code!r}")
        if policy.failure_class == FAILURE_OWNER_INTERRUPTION and exit_code != OWNER_HANDOFF_EXIT_CODE:
            raise ValueError(
                f"{FAILURE_OWNER_INTERRUPTION} requires exit_code={OWNER_HANDOFF_EXIT_CODE}, got {exit_code}"
            )
        eff_exit_code = exit_code
    else:
        eff_exit_code = policy.default_exit_code

    eff_handoff_code: str | None
    if handoff_code is not None:
        norm_hc = str(handoff_code).strip().upper()
        if norm_hc not in _VALID_CODE_SET:
            raise ValueError(
                f"invalid handoff_code {handoff_code!r}; expected one of {', '.join(VALID_HANDOFF_CODES)}"
            )
        eff_handoff_code = norm_hc
    else:
        eff_handoff_code = policy.default_handoff_code

    sec = tuple(str(s) for s in secrets if s)
    safe_reason = redact_text(str(reason or "").strip(), sec) or policy.failure_class
    safe_summary = redact_text(str(summary if summary is not None else policy.summary).strip(), sec)
    retries_remaining = max(0, policy.max_retries - retry_attempt) if policy.retryable else 0
    can_retry = bool(policy.retryable and retry_attempt < policy.max_retries)

    outcome: dict[str, Any] = {
        "schema": FAILURE_OUTCOME_SCHEMA,
        "failure_class": policy.failure_class,
        "reason": safe_reason,
        "summary": safe_summary,
        "exit_code": eff_exit_code,
        "handoff_code": eff_handoff_code,
        "retryable": policy.retryable,
        "max_retries": policy.max_retries,
        "retry_attempt": retry_attempt,
        "retries_remaining": retries_remaining,
        "can_retry": can_retry,
        "backoff_s": policy.backoff_s,
        "requires_owner_auth": policy.requires_owner_auth,
        "driver_causation_allowed": policy.driver_causation_allowed,
        "policy": policy.to_dict(),
    }
    if stage is not None and str(stage).strip():
        outcome["stage"] = redact_text(str(stage).strip(), sec)
    if details is not None:
        if not isinstance(details, Mapping):
            raise ValueError("failure outcome details must be a mapping")
        redacted_details = _redact_obj(dict(details), sec)
        if redacted_details:
            outcome["details"] = redacted_details
    return outcome


def classify_owner_handoff(
    handoff: OwnerHandoff,
    *,
    stage: str | None = None,
) -> dict[str, Any]:
    """Classify an `OwnerHandoff` exception into the canonical 8-class failure taxonomy."""
    failure_class = (
        FAILURE_TRANSPORT_LOSS
        if handoff.code == WAIT_USB_REPLUG
        else FAILURE_OWNER_INTERRUPTION
    )
    reason = str(handoff.details.get("interruption_reason") or handoff.code.lower())
    return classify_failure_outcome(
        failure_class,
        reason=reason,
        summary=handoff.explanation,
        exit_code=OWNER_HANDOFF_EXIT_CODE,
        handoff_code=handoff.code,
        retry_attempt=0,
        stage=stage,
        details=handoff.details or None,
        secrets=handoff._secrets,
    )


def validate_failure_outcome(outcome: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a `failure_outcome` mapping against the closed 8-class failure taxonomy and retry policies."""
    if not isinstance(outcome, Mapping):
        raise ValueError("failure_outcome must be a mapping")
    if "schema" in outcome and outcome["schema"] is not None:
        if outcome["schema"] != FAILURE_OUTCOME_SCHEMA:
            raise ValueError(
                f"invalid failure_outcome schema {outcome['schema']!r}; expected {FAILURE_OUTCOME_SCHEMA!r}"
            )

    failure_class = outcome.get("failure_class")
    policy = get_failure_retry_policy(failure_class)  # type: ignore[arg-type]

    if "retryable" in outcome and outcome["retryable"] is not None:
        if not isinstance(outcome["retryable"], bool) or outcome["retryable"] != policy.retryable:
            raise ValueError(
                f"failure_class {policy.failure_class!r} requires retryable={policy.retryable}, "
                f"got {outcome['retryable']!r}"
            )
    if "max_retries" in outcome and outcome["max_retries"] is not None:
        raw_max = outcome["max_retries"]
        if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max != policy.max_retries:
            raise ValueError(
                f"failure_class {policy.failure_class!r} requires max_retries={policy.max_retries}, "
                f"got {raw_max!r}"
            )
    if "requires_owner_auth" in outcome and outcome["requires_owner_auth"] is not None:
        raw_auth = outcome["requires_owner_auth"]
        if not isinstance(raw_auth, bool) or raw_auth != policy.requires_owner_auth:
            raise ValueError(
                f"failure_class {policy.failure_class!r} requires requires_owner_auth={policy.requires_owner_auth}, "
                f"got {raw_auth!r}"
            )
    if "driver_causation_allowed" in outcome and outcome["driver_causation_allowed"] is not None:
        raw_drv = outcome["driver_causation_allowed"]
        if not isinstance(raw_drv, bool) or raw_drv != policy.driver_causation_allowed:
            raise ValueError(
                f"failure_class {policy.failure_class!r} requires "
                f"driver_causation_allowed={policy.driver_causation_allowed}, got {raw_drv!r}"
            )
    if "policy" in outcome and outcome["policy"] is not None:
        if not isinstance(outcome["policy"], Mapping):
            raise ValueError("failure_outcome.policy must be a mapping")
        expected_policy = policy.to_dict()
        for key in (
            "failure_class",
            "retryable",
            "max_retries",
            "requires_owner_auth",
            "driver_causation_allowed",
        ):
            if key in outcome["policy"] and outcome["policy"][key] != expected_policy[key]:
                raise ValueError(
                    f"failure_outcome.policy.{key} ({outcome['policy'][key]!r}) contradicts "
                    f"canonical policy ({expected_policy[key]!r}) for {policy.failure_class!r}"
                )

    raw_attempt = outcome.get("retry_attempt", 0)
    raw_exit = outcome.get("exit_code")
    raw_hc = outcome.get("handoff_code")
    raw_stage = outcome.get("stage")
    raw_details = outcome.get("details")
    raw_reason = outcome.get("reason", "")
    raw_summary = outcome.get("summary")

    if raw_stage is not None and not isinstance(raw_stage, str):
        raise ValueError("failure_outcome.stage must be a string")
    if raw_reason is not None and not isinstance(raw_reason, str):
        raise ValueError("failure_outcome.reason must be a string")
    if raw_summary is not None and not isinstance(raw_summary, str):
        raise ValueError("failure_outcome.summary must be a string")

    normalized = classify_failure_outcome(
        policy.failure_class,
        reason=raw_reason or "",
        summary=raw_summary,
        exit_code=raw_exit,
        handoff_code=raw_hc,
        retry_attempt=raw_attempt,
        stage=raw_stage,
        details=raw_details,
    )
    if "can_retry" in outcome and outcome["can_retry"] is not None:
        if not isinstance(outcome["can_retry"], bool) or outcome["can_retry"] != normalized["can_retry"]:
            raise ValueError(
                f"failure_outcome.can_retry ({outcome['can_retry']!r}) contradicts "
                f"computed can_retry={normalized['can_retry']} for {policy.failure_class!r}"
            )
    if "retries_remaining" in outcome and outcome["retries_remaining"] is not None:
        rem = outcome["retries_remaining"]
        if isinstance(rem, bool) or not isinstance(rem, int) or rem != normalized["retries_remaining"]:
            raise ValueError(
                f"failure_outcome.retries_remaining ({rem!r}) contradicts "
                f"computed retries_remaining={normalized['retries_remaining']} for {policy.failure_class!r}"
            )
    return normalized
