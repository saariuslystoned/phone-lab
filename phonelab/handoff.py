"""Structured exit-20 owner handoffs (D10) with bounded confirmation and zero background services."""
from __future__ import annotations

from typing import Any, Callable, Mapping

from .adb import redact_text

OWNER_HANDOFF_EXIT_CODE = 20
HANDOFF_SCHEMA = "phonelab.owner-handoff.v1"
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
            payload["details"] = _redact_obj(self.details)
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


def _redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [_redact_obj(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _redact_obj(v) for k, v in value.items()}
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
