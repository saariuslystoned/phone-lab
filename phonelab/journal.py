"""Durable session journals (D8) and personal-role fail-closed recovery (D9).

Design invariants:
- Single-host cooperative authority: no daemon and no device-side dead-man timers.
  An expired persistent `--session` stays unrestored until the next `phonelab`
  invocation on the authoritative host.
- Private `0o600` journals written via `O_NOFOLLOW`, `fsync`, and atomic `os.replace`.
- Every covered mutation durably records intent (`state="pending"`) with device identity,
  boot context, lease generation, original and intended values BEFORE touching the device,
  then records completion (`state="applied"`) separately.
- Unchanged-value and owner-edit protection apply identically during BOTH normal teardown
  and crash recovery.
- Uncertain recovery retains the journal and fails closed with `OwnerHandoff(WAIT_RESTORE)` (exit 20).
- Nested `lock run` inside a persistent `--session` lease opens a child journal that restores
  only its own changes back to the outer session's applied values and NEVER finalizes the outer session.
- State checks observe a closed non-root allowlist and never write to the device. Raw baselines stay in
  the journal; results carry only a redacted status, and a required check that is not `restored`
  retains the journal and hands off to the owner (exit 20).
- Stage checkpoints are private host files that outlive a lease. A resume reuses one only when the protocol,
  the artifacts, and the block position all still match; anything unreadable or altered is refused.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .adb import AdbError, redact_text
from .handoff import (
    MAX_CONFIRMATION_ATTEMPTS,
    WAIT_RESTORE,
    WAIT_UNLOCK,
    OwnerHandoff,
    confirm_once_or_handoff,
)

JOURNAL_SCHEMA = "phonelab.session-journal.v1"
DEFAULT_DEVICE_ROLE = "personal"
VALID_DEVICE_ROLES = frozenset({"lab", "personal"})
DEFAULT_SESSION_TTL_S = 900.0
RECOMMENDED_SESSION_RENEW_S = 300.0
DEFAULT_MIN_FREE_STORAGE_BYTES = 50 * 1024 * 1024  # 50 MiB
DEFAULT_MAX_BATTERY_TEMP_C = 45.0
DEFAULT_MAX_THERMAL_STATUS = 3
DEFAULT_DRAIN_TIMEOUT_S = 5.0

ENV_SESSION_JOURNAL_ID = "PHONELAB_SESSION_JOURNAL_ID"

SESSION_TTL_GUIDANCE = (
    f"No background daemon runs between turns: an expired persistent --session stays unrestored "
    f"until the next phonelab invocation on the authoritative host. For multi-turn agent loops, "
    f"prefer `lock run` for single commands or use `--session --ttl {int(DEFAULT_SESSION_TTL_S)}` "
    f"and call `phonelab lock renew` every ~{int(RECOMMENDED_SESSION_RENEW_S)}s."
)

_ACTIVE_JOURNAL_STATES = frozenset({"open", "finalizing", "wait_restore", "quarantined"})
_TERMINAL_MUTATION_STATES = frozenset(
    {"restored", "skipped_owner_edit", "skipped_already_original", "skipped_transient_reboot"}
)
_WAKEFULNESS_RE = re.compile(r"mWakefulness\s*=\s*([A-Za-z]+)")
_THERMAL_STATUS_RE = re.compile(r"Thermal Status:\s*(\d+)")
_BATT_TEMP_RE = re.compile(r"^\s*temperature:\s*(\d+)\s*$", re.M | re.I)
_UNSAFE_DEVICE_ROOTS = frozenset(
    {"/", "/data", "/data/local", "/data/local/tmp", "/sdcard", "/sdcard/Download", "/storage"}
)
_GLOB_CHARS = frozenset({"*", "?", "[", "]"})


@dataclass(frozen=True)
class MutationSpec:
    kind: str
    namespace: str
    key: str
    persistent_across_reboot: bool
    validator: Callable[[str], str]


def _validate_int_range(lo: int, hi: int, label: str) -> Callable[[str], str]:
    def _check(raw: str) -> str:
        s = str(raw).strip()
        try:
            val = int(s)
        except ValueError as exc:
            raise ValueError(f"{label} must be an integer in {lo}..{hi}, got {raw!r}") from exc
        if val < lo or val > hi:
            raise ValueError(f"{label} must be in {lo}..{hi}, got {val}")
        return str(val)

    return _check


def _validate_choice(choices: tuple[str, ...], label: str) -> Callable[[str], str]:
    allowed = set(choices)

    def _check(raw: str) -> str:
        s = str(raw).strip()
        if s not in allowed:
            raise ValueError(f"{label} must be one of {sorted(allowed)}, got {raw!r}")
        return s

    return _check


def _validate_wake(raw: str) -> str:
    low = str(raw).strip().casefold()
    if low in ("awake", "on", "wake", "wakeup", "1", "true"):
        return "Awake"
    if low in ("asleep", "off", "sleep", "dozing", "0", "false"):
        return "Asleep"
    raise ValueError(f"wake value must be 'Awake' or 'Asleep', got {raw!r}")


MUTATION_SPECS: dict[str, MutationSpec] = {
    "music_volume": MutationSpec(
        kind="music_volume",
        namespace="system",
        key="volume_music_speaker",
        persistent_across_reboot=True,
        validator=_validate_int_range(0, 30, "music_volume"),
    ),
    "music_mute": MutationSpec(
        kind="music_mute",
        namespace="system",
        key="volume_music_mute",
        persistent_across_reboot=True,
        validator=_validate_choice(("0", "1"), "music_mute"),
    ),
    "brightness": MutationSpec(
        kind="brightness",
        namespace="system",
        key="screen_brightness",
        persistent_across_reboot=True,
        validator=_validate_int_range(0, 255, "brightness"),
    ),
    "brightness_mode": MutationSpec(
        kind="brightness_mode",
        namespace="system",
        key="screen_brightness_mode",
        persistent_across_reboot=True,
        validator=_validate_choice(("0", "1"), "brightness_mode"),
    ),
    "accelerometer_rotation": MutationSpec(
        kind="accelerometer_rotation",
        namespace="system",
        key="accelerometer_rotation",
        persistent_across_reboot=True,
        validator=_validate_choice(("0", "1"), "accelerometer_rotation"),
    ),
    "user_rotation": MutationSpec(
        kind="user_rotation",
        namespace="system",
        key="user_rotation",
        persistent_across_reboot=True,
        validator=_validate_choice(("0", "1", "2", "3"), "user_rotation"),
    ),
    "stay_awake": MutationSpec(
        kind="stay_awake",
        namespace="global",
        key="stay_on_while_plugged_in",
        persistent_across_reboot=True,
        validator=_validate_int_range(0, 7, "stay_awake"),
    ),
    "wake": MutationSpec(
        kind="wake",
        namespace="power",
        key="wakefulness",
        persistent_across_reboot=False,
        validator=_validate_wake,
    ),
}

COVERED_MUTATION_KINDS = frozenset(MUTATION_SPECS.keys())

STATE_CHECK_SCHEMA = "phonelab.state-check.v1"
STATE_RESULT_SCHEMA = "phonelab.state-result.v1"
MAX_STATE_CHECKS = 32

STATE_RESTORED = "restored"
STATE_DRIFTED = "drifted"
STATE_UNVERIFIABLE = "unverifiable"
STATE_UNSUPPORTED = "unsupported"
VALID_STATE_STATUSES: tuple[str, ...] = (
    STATE_RESTORED,
    STATE_DRIFTED,
    STATE_UNVERIFIABLE,
    STATE_UNSUPPORTED,
)
_OBSERVED = "observed"

_AUDIO_STREAMS: dict[int, str] = {1: "system", 2: "ring", 3: "music", 4: "alarm", 5: "notification"}

# The closed allowlist: category -> target -> the one read-only command that observes it.
# `gpu_health` runs the fixed `faults.check_stuck_gpu` probes instead of a single command.
_STATE_CHECK_ARGV: dict[str, dict[str, tuple[str, ...]]] = {
    "settings": {
        f"{namespace}/{key}": ("settings", "get", namespace, key)
        for namespace, key in (
            ("system", "screen_brightness"),
            ("system", "screen_brightness_mode"),
            ("system", "screen_off_timeout"),
            ("system", "accelerometer_rotation"),
            ("system", "user_rotation"),
            ("system", "min_refresh_rate"),
            ("system", "peak_refresh_rate"),
            ("system", "volume_music_mute"),
            ("global", "stay_on_while_plugged_in"),
            ("global", "low_power"),
            ("global", "window_animation_scale"),
            ("global", "transition_animation_scale"),
            ("global", "animator_duration_scale"),
            ("global", "enable_gpu_debug_layers"),
            ("global", "gpu_debug_app"),
            ("global", "gpu_debug_layers"),
        )
    },
    "debug_gpu_props": {
        prop: ("getprop", prop)
        for prop in (
            "debug.egl.hw",
            "debug.gles.layers",
            "debug.hwui.overdraw",
            "debug.hwui.profile",
            "debug.hwui.renderer",
            "debug.renderengine.backend",
            "debug.vulkan.layers",
        )
    },
    "audio_volume": {
        stream: ("settings", "get", "system", f"volume_{stream}_speaker") for stream in _AUDIO_STREAMS.values()
    },
    "driver_binding_identity": {
        "egl_hal": ("getprop", "ro.hardware.egl"),
        "vulkan_hal": ("getprop", "ro.hardware.vulkan"),
        "updatable_driver": ("getprop", "ro.gfx.driver.0"),
    },
    # Covers the device shell environment only; a non-root shell cannot read another app's environment.
    "hud_env_absence": {
        key: ("env",) for key in ("DXVK_HUD", "GALLIUM_HUD", "MANGOHUD", "MANGOHUD_CONFIG", "VK_INSTANCE_LAYERS")
    },
    "gpu_health": {"gpu": ()},
    "screen_lock_observation": {"keyguard": ("dumpsys", "window", "policy")},
}
VALID_STATE_CHECK_CATEGORIES = frozenset(_STATE_CHECK_ARGV)

# These categories assert a fixed good state; every other category compares with its baseline.
_REQUIRED_STATE: dict[str, str] = {"hud_env_absence": "absent", "gpu_health": "healthy"}

WORKFLOW_COMPLETED = "completed"
WORKFLOW_THERMAL_ABORT = "thermal_abort"
WORKFLOW_COOLDOWN_TIMEOUT = "cooldown_timeout"
WORKFLOW_STAGE_FAILED = "stage_failed"
WORKFLOW_STAGE_TIMEOUT = "stage_timeout"
WORKFLOW_LEASE_LOST = "lease_lost"
WORKFLOW_INTERRUPTED_TRANSPORT = "interrupted_transport"
WORKFLOW_HOST_STALL = "host_stall"
VALID_WORKFLOW_VERDICTS: tuple[str, ...] = (
    WORKFLOW_COMPLETED,
    WORKFLOW_THERMAL_ABORT,
    WORKFLOW_COOLDOWN_TIMEOUT,
    WORKFLOW_STAGE_FAILED,
    WORKFLOW_STAGE_TIMEOUT,
    WORKFLOW_LEASE_LOST,
    WORKFLOW_INTERRUPTED_TRANSPORT,
    WORKFLOW_HOST_STALL,
)

STAGE_CHECKPOINT_SCHEMA = "phonelab.stage-checkpoint.v1"
STAGE_CHECKPOINT_FILE_SCHEMA = "phonelab.stage-checkpoint-file.v1"
CHECKPOINT_COMPLETED = "completed"
CHECKPOINT_INTERRUPTED = "interrupted"
CHECKPOINT_FAILED = "failed"
VALID_CHECKPOINT_STATUSES: tuple[str, ...] = (CHECKPOINT_COMPLETED, CHECKPOINT_INTERRUPTED, CHECKPOINT_FAILED)
_MAX_CHECKPOINT_BYTES = 4 * 1024 * 1024
_MAX_CHECKPOINT_TEXT = 256
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_CHECKPOINT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")

_CHECK_ID_RE = re.compile(r"sc-[1-9][0-9]{0,2}")
_KEYGUARD_SHOWING_RE = re.compile(r"^\s*showing=(true|false)\b", re.M)
_STATE_UNSUPPORTED_RE = re.compile(r"can't find service|inaccessible or not found|unknown command", re.I)
_GPU_HEALTH_SAMPLES = 3
_GPU_HEALTH_INTERVAL_S = 0.5


@dataclass(frozen=True)
class StateCheck:
    """One allowlisted observation. Error messages never repeat the rejected input."""

    check_id: str
    category: str
    target: str
    required: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.check_id, str) or not _CHECK_ID_RE.fullmatch(self.check_id):
            raise ValueError("state check id is malformed")
        if not isinstance(self.category, str) or self.category not in _STATE_CHECK_ARGV:
            raise ValueError(f"unknown state check category; expected one of {sorted(_STATE_CHECK_ARGV)}")
        if not isinstance(self.target, str) or self.target not in _STATE_CHECK_ARGV[self.category]:
            raise ValueError(
                f"{self.category} target is not allowlisted; expected one of "
                f"{sorted(_STATE_CHECK_ARGV[self.category])}"
            )
        if not isinstance(self.required, bool):
            raise ValueError("state check 'required' must be a boolean")

    @classmethod
    def from_spec(cls, spec: Mapping[str, Any], *, check_id: str) -> StateCheck:
        """Parse a caller spec: `category`, `target`, and optional `required` (default true) and `schema`."""
        if not isinstance(spec, Mapping) or not {"category", "target"} <= set(spec):
            raise ValueError("state check spec must be an object with 'category' and 'target'")
        if set(spec) - {"schema", "category", "target", "required"}:
            raise ValueError("state check spec has unsupported fields; checks only observe state")
        if spec.get("schema", STATE_CHECK_SCHEMA) != STATE_CHECK_SCHEMA:
            raise ValueError(f"state check schema must be {STATE_CHECK_SCHEMA}")
        target = spec["target"]
        if spec["category"] == "audio_volume" and type(target) is int:
            target = _AUDIO_STREAMS.get(target)
        return cls(check_id, spec["category"], target, spec.get("required", True))

    @property
    def argv(self) -> tuple[str, ...]:
        return _STATE_CHECK_ARGV[self.category][self.target]

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": STATE_CHECK_SCHEMA,
            "check_id": self.check_id,
            "category": self.category,
            "target": self.target,
            "required": self.required,
        }


@dataclass(frozen=True)
class StateResult:
    """Exportable outcome of one check: a redacted status with no target or observed value."""

    check_id: str
    category: str
    required: bool
    status: str

    def __post_init__(self) -> None:
        if not isinstance(self.check_id, str) or not _CHECK_ID_RE.fullmatch(self.check_id):
            raise ValueError("state result id is malformed")
        if not isinstance(self.category, str) or self.category not in _STATE_CHECK_ARGV:
            raise ValueError("state result category is unknown")
        if not isinstance(self.required, bool):
            raise ValueError("state result 'required' must be a boolean")
        if self.status not in VALID_STATE_STATUSES:
            raise ValueError(f"state result status must be one of {VALID_STATE_STATUSES}")

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> StateResult:
        fields = {"schema", "check_id", "category", "required", "status"}
        if not isinstance(record, Mapping) or set(record) != fields:
            raise ValueError(f"state result must have exactly the fields {sorted(fields)}")
        if record["schema"] != STATE_RESULT_SCHEMA:
            raise ValueError(f"state result schema must be {STATE_RESULT_SCHEMA}")
        return cls(record["check_id"], record["category"], record["required"], record["status"])

    @property
    def blocks_completion(self) -> bool:
        return self.required and self.status != STATE_RESTORED

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": STATE_RESULT_SCHEMA,
            "check_id": self.check_id,
            "category": self.category,
            "required": self.required,
            "status": self.status,
        }


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _is_utc_timestamp(value: Any) -> bool:
    try:
        return datetime.fromisoformat(value).utcoffset() == timedelta(0)
    except (TypeError, ValueError):
        return False


@dataclass(frozen=True)
class StageCheckpoint:
    """Durable outcome of one workflow stage. Error messages never repeat the rejected input.

    `artifact_sha256` is one digest or a name-to-digest map. `block_position` is any JSON value that places
    the stage in a benchmark plan, such as an ABBA/BAAB block and slot.
    """

    run_id: str
    stage_id: str
    stage_index: int
    status: str
    protocol_digest: str
    artifact_sha256: Mapping[str, str] | str | None = None
    block_position: Any = None
    completed_at_utc: str | None = None
    interruption_reason: str | None = None
    revalidated: bool = False

    def __post_init__(self) -> None:
        for name in ("run_id", "stage_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not _CHECKPOINT_NAME_RE.fullmatch(value):
                raise ValueError(f"checkpoint {name} is malformed")
        if type(self.stage_index) is not int or self.stage_index < 1:
            raise ValueError("checkpoint stage_index must be a positive integer")
        if self.status not in VALID_CHECKPOINT_STATUSES:
            raise ValueError(f"checkpoint status must be one of {VALID_CHECKPOINT_STATUSES}")
        if not isinstance(self.protocol_digest, str) or not _SHA256_RE.fullmatch(self.protocol_digest):
            raise ValueError("checkpoint protocol_digest must be a lowercase SHA-256")
        object.__setattr__(self, "artifact_sha256", _checked_artifacts(self.artifact_sha256))
        object.__setattr__(self, "block_position", _checked_block_position(self.block_position))
        if self.status == CHECKPOINT_COMPLETED:
            if not _is_utc_timestamp(self.completed_at_utc) or self.interruption_reason is not None:
                raise ValueError("a completed checkpoint needs completed_at_utc in UTC and no interruption_reason")
        elif self.completed_at_utc is not None:
            raise ValueError("only a completed checkpoint has completed_at_utc")
        reason = self.interruption_reason
        if reason is not None and (not isinstance(reason, str) or len(reason) > _MAX_CHECKPOINT_TEXT):
            raise ValueError(f"checkpoint interruption_reason must be text of at most {_MAX_CHECKPOINT_TEXT} characters")
        if not isinstance(self.revalidated, bool):
            raise ValueError("checkpoint 'revalidated' must be a boolean")

    @classmethod
    def from_record(cls, record: Any) -> StageCheckpoint:
        fields = set(cls.__dataclass_fields__)
        if not isinstance(record, Mapping) or set(record) != fields | {"schema"}:
            raise ValueError(f"checkpoint must have exactly the fields {sorted(fields | {'schema'})}")
        if record["schema"] != STAGE_CHECKPOINT_SCHEMA:
            raise ValueError(f"checkpoint schema must be {STAGE_CHECKPOINT_SCHEMA}")
        return cls(**{name: record[name] for name in fields})

    def to_record(self) -> dict[str, Any]:
        return {"schema": STAGE_CHECKPOINT_SCHEMA, **{name: getattr(self, name) for name in self.__dataclass_fields__}}


def _checked_artifacts(value: Any) -> dict[str, str] | str | None:
    """Return a copy of an artifact digest or digest map, or raise `ValueError`."""
    if value is None:
        return None
    digests = value if isinstance(value, Mapping) else {"artifact": value}
    for name, digest in digests.items():
        if not isinstance(name, str) or not name or len(name) > _MAX_CHECKPOINT_TEXT:
            raise ValueError("artifact names must be short non-empty text")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise ValueError("artifact digests must be lowercase SHA-256")
    return dict(value) if isinstance(value, Mapping) else value


def _checked_block_position(value: Any) -> Any:
    """Return the JSON form of a block position (tuples become lists), or raise `ValueError`."""
    try:
        text = _canonical_json(dict(value) if isinstance(value, Mapping) else value)
    except (TypeError, ValueError):
        raise ValueError("block_position must be a JSON value") from None
    if len(text) > _MAX_CHECKPOINT_TEXT:
        raise ValueError("block_position is too long")
    return json.loads(text)


def _checkpoint_refusal(reason: str, message: str) -> Any:
    from .lock import LockError

    return LockError(
        message,
        reason=reason,
        retryable=False,
        next_action="inspect the checkpoint, or choose a new checkpoint path to run every stage again",
        exit_code=3,
    )


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key")
    return out


def load_stage_checkpoints(path: str | Path) -> list[StageCheckpoint]:
    """Return every checkpoint in `path` in stage order, or `[]` when the file does not exist.

    Raises `LockError(reason="checkpoint_corrupt")` for a file that is a link, not private, or not exactly
    what `write_stage_checkpoint` wrote. The stored checksum finds damage and edits; it is not a signature.
    """
    try:
        fd = os.open(Path(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return []
    except OSError:
        raise _checkpoint_refusal("checkpoint_corrupt", "stage checkpoint file could not be opened") from None
    try:
        with os.fdopen(fd, "rb") as fh:
            info = os.fstat(fh.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("not a private file of this user")
            raw = fh.read(_MAX_CHECKPOINT_BYTES + 1)
        if len(raw) > _MAX_CHECKPOINT_BYTES:
            raise ValueError("too large")
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
        if not isinstance(data, dict) or set(data) != {"schema", "checkpoints", "checkpoints_sha256"}:
            raise ValueError("unexpected fields")
        if data["schema"] != STAGE_CHECKPOINT_FILE_SCHEMA or not isinstance(data["checkpoints"], list):
            raise ValueError("unexpected schema")
        if data["checkpoints_sha256"] != hashlib.sha256(_canonical_json(data["checkpoints"]).encode()).hexdigest():
            raise ValueError("checksum mismatch")
        checkpoints = [StageCheckpoint.from_record(record) for record in data["checkpoints"]]
        if not checkpoints or [c.stage_index for c in checkpoints] != sorted({c.stage_index for c in checkpoints}):
            raise ValueError("stages are missing, repeated, or out of order")
        if len({(c.run_id, c.protocol_digest) for c in checkpoints}) != 1:
            raise ValueError("mixed runs")
    except (OSError, ValueError, RecursionError) as exc:
        detail = "not valid JSON" if isinstance(exc, (json.JSONDecodeError, UnicodeError)) else str(exc)
        raise _checkpoint_refusal("checkpoint_corrupt", f"stage checkpoint file is not usable: {detail}") from None
    return checkpoints


def load_stage_checkpoint(path: str | Path, *, stage_index: int | None = None) -> StageCheckpoint | None:
    """Return the checkpoint for `stage_index`, or the latest one. `None` means that there is none."""
    found = [c for c in load_stage_checkpoints(path) if stage_index in (None, c.stage_index)]
    return found[-1] if found else None


def write_stage_checkpoint(path: str | Path, checkpoint: StageCheckpoint) -> Path:
    """Atomically add or replace one stage's checkpoint (`0o600`) and keep every other stage.

    Refuses to add to a file from another run or protocol. The caller must be the only writer; a workflow
    run holds the device lease while it writes.
    """
    from .lock import _write_json_atomic

    target = Path(path)
    kept = [c for c in load_stage_checkpoints(target) if c.stage_index != checkpoint.stage_index]
    if any((c.run_id, c.protocol_digest) != (checkpoint.run_id, checkpoint.protocol_digest) for c in kept):
        raise _checkpoint_refusal("checkpoint_mismatch", "stage checkpoint file belongs to another run")
    records = [c.to_record() for c in sorted([*kept, checkpoint], key=lambda c: c.stage_index)]
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write_json_atomic(
        target,
        {
            "schema": STAGE_CHECKPOINT_FILE_SCHEMA,
            "checkpoints": records,
            "checkpoints_sha256": hashlib.sha256(_canonical_json(records).encode()).hexdigest(),
        },
    )
    # The rename itself must survive a host crash, or a finished stage would run twice.
    dir_fd = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return target


def sha256_file(path: str | Path) -> str:
    """Return the SHA-256 of a regular file, without following a link."""
    fd = os.open(Path(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise OSError("not a regular file")
        return hashlib.file_digest(fh, "sha256").hexdigest()


def validate_checkpoint_for_resume(
    checkpoint: StageCheckpoint | Mapping[str, Any],
    *,
    protocol_digest: str,
    stage_id: str | None = None,
    stage_index: int | None = None,
    artifact_sha256: Mapping[str, str] | str | None = None,
    block_position: Any = None,
    artifact_paths: Mapping[str, str | Path] | None = None,
) -> bool:
    """Return True when the stage may be skipped, or False when it never completed and must run.

    Raises `LockError` (`checkpoint_corrupt` or `checkpoint_mismatch`) when the checkpoint is malformed or was
    made under another protocol, stage, artifact set, or block position. `artifact_paths` maps recorded
    artifact names to files (for a single unnamed digest, one entry of any name); each must match on disk.
    """
    try:
        if not isinstance(checkpoint, StageCheckpoint):
            checkpoint = StageCheckpoint.from_record(checkpoint)
    except ValueError as exc:
        raise _checkpoint_refusal("checkpoint_corrupt", f"stage checkpoint is malformed: {exc}") from None
    recorded = checkpoint.artifact_sha256
    wanted = {
        "protocol": (checkpoint.protocol_digest, protocol_digest),
        "stage id": (checkpoint.stage_id, stage_id if stage_id is not None else checkpoint.stage_id),
        "stage index": (checkpoint.stage_index, stage_index if stage_index is not None else checkpoint.stage_index),
        # "No artifacts" has two spellings, which mean the same.
        "artifacts": (recorded or None, _checked_artifacts(artifact_sha256) or None),
        "block position": (
            _canonical_json(checkpoint.block_position),
            _canonical_json(_checked_block_position(block_position)),
        ),
    }
    for what, (found, expected) in wanted.items():
        if found != expected:
            raise _checkpoint_refusal("checkpoint_mismatch", f"stage checkpoint was made with another {what}")
    if checkpoint.status != CHECKPOINT_COMPLETED:
        return False
    if artifact_paths and isinstance(recorded, str) and len(artifact_paths) == 1:
        recorded = dict.fromkeys(artifact_paths, recorded)
    for name, path in (artifact_paths or {}).items():
        expected_digest = recorded.get(name) if isinstance(recorded, Mapping) else None
        try:
            matches = expected_digest is not None and sha256_file(path) == expected_digest
        except OSError:
            matches = False
        if not matches:
            raise _checkpoint_refusal(
                "checkpoint_mismatch", "an artifact of a completed stage is missing or differs from its checkpoint"
            )
    return True


def journal_path_for(lock_dir: Path, device: str) -> Path:
    from .lock import _sanitize_key

    return lock_dir / f"journal-{_sanitize_key(device)}.json"


def child_journal_path_for(lock_dir: Path, device: str, journal_id: str) -> Path:
    from .lock import _sanitize_key

    return lock_dir / f"journal-{_sanitize_key(device)}.child-{_sanitize_key(journal_id)}.json"


def _find_journal_path_by_id(lock_dir: Path, device: str, journal_id: str | None) -> Path | None:
    from .lock import _read_json_nofollow, _sanitize_key

    if not lock_dir.exists():
        return None
    key = _sanitize_key(device)
    outer = journal_path_for(lock_dir, key)
    if journal_id is None:
        return outer if outer.exists() else None
    if outer.exists():
        data = _read_json_nofollow(outer)
        if data is not None and data.get("journal_id") == journal_id:
            return outer
    child = child_journal_path_for(lock_dir, key, journal_id)
    if child.exists():
        return child
    prefix = f"journal-{key}.child-"
    for cand in sorted(lock_dir.glob(f"{prefix}*.json")):
        if cand.is_symlink():
            continue
        data = _read_json_nofollow(cand)
        if data is not None and data.get("journal_id") == journal_id:
            return cand
    return None


def list_journal_paths(lock_dir: Path, device: str) -> list[tuple[Path, dict[str, Any]]]:
    """Return all active/unresolved `(path, data)` pairs for `device`, children LIFO then outer."""
    from .lock import LockError, _read_json_nofollow, _sanitize_key

    if not lock_dir.exists():
        return []
    key = _sanitize_key(device)
    children: list[tuple[Path, dict[str, Any]]] = []
    prefix = f"journal-{key}.child-"
    for cand in sorted(lock_dir.glob(f"{prefix}*.json")):
        try:
            data = _read_json_nofollow(cand)
        except LockError:
            raise
        if data is not None and data.get("status") != "finalized":
            children.append((cand, data))
    children.sort(
        key=lambda item: float(item[1].get("created_at_epoch") or 0.0),
        reverse=True,
    )
    out: list[tuple[Path, dict[str, Any]]] = list(children)
    outer = journal_path_for(lock_dir, key)
    if outer.exists():
        data = _read_json_nofollow(outer)
        if data is not None and data.get("status") != "finalized":
            out.append((outer, data))
    return out


def list_unresolved_journals(lock_dir: str | Path | None, device: str) -> list[dict[str, Any]]:
    """Return sanitized metadata records for all unresolved journals on `device`."""
    from .lock import resolve_lock_dir

    resolved = resolve_lock_dir(lock_dir)
    items = list_journal_paths(resolved, device)
    return [sanitize_journal_summary(data) for _path, data in items]


def sanitize_journal_summary(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return a concise, redacted journal summary safe for `lock status` and `devices`."""
    mutations = data.get("mutations") if isinstance(data.get("mutations"), list) else []
    pending_count = sum(1 for m in mutations if isinstance(m, dict) and m.get("state") == "pending")
    uncertain_count = sum(1 for m in mutations if isinstance(m, dict) and m.get("state") == "uncertain")
    active_count = sum(
        1 for m in mutations if isinstance(m, dict) and m.get("state") not in _TERMINAL_MUTATION_STATES
    )
    procs = data.get("owned_processes") if isinstance(data.get("owned_processes"), list) else []
    files = data.get("owned_files") if isinstance(data.get("owned_files"), list) else []
    verdict = data.get("workflow_verdict")
    return {
        **({"workflow_verdict": verdict} if verdict in VALID_WORKFLOW_VERDICTS else {}),
        "journal_id": str(data.get("journal_id") or ""),
        "parent_journal_id": data.get("parent_journal_id"),
        "device": str(data.get("device") or "unknown"),
        "role": str(data.get("role") or DEFAULT_DEVICE_ROLE),
        "owner": str(data.get("owner") or ""),
        "mode": str(data.get("mode") or "run"),
        "status": str(data.get("status") or "open"),
        "generation": data.get("generation"),
        "mutation_count": len(mutations),
        "active_mutation_count": active_count,
        "pending_count": pending_count,
        "uncertain_count": uncertain_count,
        "unstopped_process_count": sum(
            1 for p in procs if isinstance(p, dict) and not p.get("stopped")
        ),
        "unremoved_file_count": sum(
            1 for f in files if isinstance(f, dict) and not f.get("removed")
        ),
        "wait_restore_reason": redact_text(str(data["wait_restore_reason"]))
        if data.get("wait_restore_reason")
        else None,
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
    }


def resolve_device_role(
    *,
    device_key: str | None = None,
    query: str | None = None,
    serial: str | None = None,
    pool_config: Any = None,
) -> str:
    """Resolve device role with D9 default `'personal'` and fail-closed on unknown roles."""
    from .devices import load_pool_config, resolve_pool_entry
    from .lock import LockError

    try:
        cfg = pool_config if hasattr(pool_config, "devices") else load_pool_config(pool_config)
    except AdbError as exc:
        raise LockError(
            f"failed to validate device role: {exc}",
            reason="unknown_role",
            retryable=False,
            exit_code=3,
        ) from None

    entry = None
    try:
        if serial:
            entry = resolve_pool_entry(serial=serial, pool_config=cfg)
        if entry is None and query:
            entry = resolve_pool_entry(query=query, pool_config=cfg)
        if entry is None and device_key:
            entry = resolve_pool_entry(query=device_key, pool_config=cfg)
    except AdbError as exc:
        raise LockError(
            str(exc),
            reason="ambiguous_selector",
            retryable=False,
            exit_code=2,
        ) from None

    if entry is None:
        return DEFAULT_DEVICE_ROLE
    role = getattr(entry, "role", None)
    if not isinstance(role, str) or role not in VALID_DEVICE_ROLES:
        raise LockError(
            f"unknown device role {role!r} for {entry.alias!r}; failing closed (expected 'lab' or 'personal')",
            reason="unknown_role",
            retryable=False,
            next_action="set role to 'lab' or 'personal' in pool.json",
            exit_code=3,
        )
    return role


def _read_boot_id(adb: Any) -> str:
    if adb is None or not hasattr(adb, "shell"):
        return ""
    try:
        raw = adb.shell("cat", "/proc/sys/kernel/random/boot_id", timeout=5)
    except Exception:
        return ""
    return (raw or "").strip().splitlines()[0].strip() if (raw or "").strip() else ""


def hashed_hardware_id(adb: Any) -> str:
    """Return the short hash that tells two devices of one model apart, without contacting the device."""
    hw_id = str(getattr(adb, "hardware_id", "") or "").strip()
    serial = str(getattr(adb, "serial", "") or "").strip()
    return hw_id or (hashlib.sha256(serial.encode("utf-8")).hexdigest()[:8] if serial else "")


def read_device_identity(adb: Any, *, device_key: str) -> dict[str, str]:
    """Read a sanitized device identity snapshot (never exposes raw serials)."""
    if adb is None:
        return {"device_key": device_key, "hardware_id": "", "boot_id": "", "model": ""}
    hw_id = hashed_hardware_id(adb)
    model = redact_text(str(getattr(adb, "model", "") or "").strip())
    boot_id = _read_boot_id(adb)
    return {
        "device_key": device_key,
        "hardware_id": hw_id,
        "boot_id": boot_id,
        "model": model,
    }


def _read_setting_value(adb: Any, spec: MutationSpec) -> str | None:
    """Read the current live value for `spec`; returns `None` when unreadable or unset."""
    if spec.kind == "wake":
        try:
            raw = adb.shell("dumpsys", "power", timeout=10)
        except Exception:
            return None
        match = _WAKEFULNESS_RE.search(raw or "")
        if not match:
            return None
        token = match.group(1).strip()
        if token.casefold() == "awake":
            return "Awake"
        if token.casefold() in ("asleep", "dozing"):
            return "Asleep"
        return token
    try:
        raw = adb.shell("settings", "get", spec.namespace, spec.key, timeout=10)
    except Exception:
        return None
    val = (raw or "").strip()
    if not val or val.casefold() == "null":
        return None
    return val


def _write_setting_value(adb: Any, spec: MutationSpec, value: str) -> None:
    """Apply `value` for `spec` on the device."""
    if spec.kind == "wake":
        norm = _validate_wake(value)
        keycode = "KEYCODE_WAKEUP" if norm == "Awake" else "KEYCODE_SLEEP"
        adb.shell("input", "keyevent", keycode, timeout=10)
        return
    adb.shell("settings", "put", spec.namespace, spec.key, str(value), timeout=10)


def _parse_df_available_bytes(df_output: str) -> int | None:
    lines = [ln.strip() for ln in (df_output or "").splitlines() if ln.strip()]
    for line in reversed(lines):
        if line.casefold().startswith("filesystem"):
            continue
        parts = line.split()
        if len(parts) >= 4:
            try:
                avail_kib = int(parts[3])
                if avail_kib >= 0:
                    return avail_kib * 1024
            except ValueError:
                continue
    return None


def preflight_storage_and_thermal(
    adb: Any,
    *,
    min_free_bytes: int = DEFAULT_MIN_FREE_STORAGE_BYTES,
    max_battery_temp_c: float = DEFAULT_MAX_BATTERY_TEMP_C,
    max_thermal_status: int = DEFAULT_MAX_THERMAL_STATUS,
    storage_probe: Callable[[], int | None] | None = None,
    thermal_probe: Callable[[], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Fail-closed preflight checking device free storage and thermal limits before mutating."""
    from .lock import LockError

    free_bytes: int | None = None
    if storage_probe is not None:
        free_bytes = storage_probe()
        if free_bytes is None or int(free_bytes) < int(min_free_bytes):
            raise LockError(
                f"insufficient device storage for journaled mutation "
                f"(free={free_bytes}, required={min_free_bytes} bytes)",
                reason="insufficient_storage",
                retryable=False,
                next_action="free storage on the device before retrying the mutation",
                exit_code=4,
            )
    elif adb is not None and hasattr(adb, "shell"):
        try:
            df_out = adb.shell("df", "-k", "/data/local/tmp", timeout=10)
        except Exception:
            df_out = ""
        if df_out and df_out.strip():
            parsed = _parse_df_available_bytes(df_out)
            if parsed is None or parsed < int(min_free_bytes):
                raise LockError(
                    f"insufficient device storage for journaled mutation "
                    f"(free={parsed}, required={min_free_bytes} bytes)",
                    reason="insufficient_storage",
                    retryable=False,
                    next_action="free storage on the device before retrying the mutation",
                    exit_code=4,
                )
            free_bytes = parsed

    thermal_status: int | None = None
    battery_temp_c: float | None = None
    if thermal_probe is not None:
        info = thermal_probe() or {}
        if info.get("status") is not None:
            thermal_status = int(info["status"])
        if info.get("battery_temp_c") is not None:
            battery_temp_c = float(info["battery_temp_c"])
    elif adb is not None and hasattr(adb, "shell"):
        try:
            th_out = adb.shell("dumpsys", "thermalservice", timeout=10)
        except Exception:
            th_out = ""
        m_st = _THERMAL_STATUS_RE.search(th_out or "")
        if m_st:
            thermal_status = int(m_st.group(1))
        try:
            bat_out = adb.shell("dumpsys", "battery", timeout=10)
        except Exception:
            bat_out = ""
        m_bt = _BATT_TEMP_RE.search(bat_out or "")
        if m_bt:
            battery_temp_c = round(int(m_bt.group(1)) / 10.0, 2)

    if thermal_status is not None and thermal_status >= int(max_thermal_status):
        raise LockError(
            f"device thermal status {thermal_status} exceeds limit (< {max_thermal_status}); refusing mutation",
            reason="thermal_limit",
            retryable=True,
            next_action="let the device cool down and retry",
            exit_code=4,
        )
    if battery_temp_c is not None and battery_temp_c > float(max_battery_temp_c):
        raise LockError(
            f"device battery temperature {battery_temp_c}C exceeds limit (<= {max_battery_temp_c}C); refusing mutation",
            reason="thermal_limit",
            retryable=True,
            next_action="let the device cool down and retry",
            exit_code=4,
        )
    return {
        "ok": True,
        "free_bytes": free_bytes,
        "thermal_status": thermal_status,
        "battery_temp_c": battery_temp_c,
    }


def _d6_journal_refusal(reason: str, message: str, *, mode_hint: str = "both") -> Any:
    from .lock import LockError

    if mode_hint == "session":
        hint = "release and re-acquire with `phonelab lock acquire --device <dev> --session` or use `phonelab lock run`"
    else:
        hint = "run under `phonelab lock run --device <dev> -- <cmd>` or acquire a session with `phonelab lock acquire --device <dev> --session`"
    return LockError(
        message,
        reason=reason,
        retryable=False,
        next_action=hint,
        exit_code=3,
    )


def _validate_lease_for_journal(
    device_key: str,
    lock_data: Mapping[str, Any] | None,
    *,
    owner: str | None,
    token: str | None,
    generation: int | None,
) -> Mapping[str, Any]:
    from .lock import _is_live_lock, _verify_lease_credentials

    if lock_data is None:
        raise _d6_journal_refusal(
            "journal_required",
            f"covered mutation on {device_key} requires an active lease with an open session journal",
        )
    if not _is_live_lock(dict(lock_data), now=time.time()):
        raise _d6_journal_refusal(
            "journal_required",
            f"lease for {device_key} is expired; covered mutation refused",
        )
    mode = str(lock_data.get("mode") or "persistent")
    if mode == "auto_short":
        raise _d6_journal_refusal(
            "journal_required",
            f"D4 auto short lease on {device_key} does not authorize covered mutations",
        )
    if mode == "persistent":
        raise _d6_journal_refusal(
            "session_journal_required",
            f"persistent lease on {device_key} was acquired without `--session`; covered mutation refused",
            mode_hint="session",
        )
    if mode not in ("run", "session"):
        raise _d6_journal_refusal(
            "journal_required",
            f"lease mode {mode!r} on {device_key} does not authorize covered mutations",
        )
    _verify_lease_credentials(
        device_key,
        lock_data,
        owner=owner,
        token=token,
        generation=generation,
    )
    return lock_data


def _is_safe_owned_file_path(path: str, scope: str) -> bool:
    if not path or not isinstance(path, str):
        return False
    if any(ch in path for ch in _GLOB_CHARS) or "\x00" in path or "\n" in path or "\r" in path:
        return False
    if ".." in Path(path).parts:
        return False
    if scope == "device":
        clean = path.rstrip("/")
        if not clean.startswith("/") or clean in _UNSAFE_DEVICE_ROOTS:
            return False
        if len(Path(clean).parts) < 3:
            return False
        return True
    if scope == "host":
        p = Path(path)
        if not p.is_absolute() or str(p) == "/":
            return False
        return True
    return False


def open_session_journal(
    device: str,
    *,
    owner: str,
    generation: int,
    mode: str = "session",
    lock_dir: str | Path | None = None,
    adb: Any = None,
    role: str | None = None,
    parent_journal_id: str | None = None,
    journal_id: str | None = None,
    device_identity: Mapping[str, Any] | None = None,
    boot_id: str | None = None,
    authority_host: str | None = None,
) -> dict[str, Any]:
    """Durably open a new `0o600` session journal bound to `generation`."""
    from .lock import (
        _ensure_lock_dir,
        _fingerprint_for,
        _iso_utc,
        _local_host_id,
        _sanitize_key,
        _write_json_atomic,
        resolve_lock_dir,
    )

    if mode not in ("run", "session", "child"):
        raise ValueError(f"invalid journal mode {mode!r}; expected run, session, or child")
    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    now = time.time()
    jid = journal_id or f"j-{generation}-{secrets.token_hex(6)}"
    if device_identity is not None:
        ident = {
            "device_key": key,
            "hardware_id": str(device_identity.get("hardware_id") or ""),
            "model": redact_text(str(device_identity.get("model") or "")),
        }
        eff_boot = boot_id if boot_id is not None else str(device_identity.get("boot_id") or "")
    else:
        raw_ident = read_device_identity(adb, device_key=key)
        ident = {
            "device_key": key,
            "hardware_id": raw_ident["hardware_id"],
            "model": raw_ident["model"],
        }
        eff_boot = boot_id if boot_id is not None else raw_ident["boot_id"]

    eff_role = role if role is not None else DEFAULT_DEVICE_ROLE
    if eff_role not in VALID_DEVICE_ROLES:
        from .lock import LockError

        raise LockError(
            f"unknown device role {eff_role!r}; failing closed",
            reason="unknown_role",
            retryable=False,
            exit_code=3,
        )

    record: dict[str, Any] = {
        "schema": JOURNAL_SCHEMA,
        "journal_id": jid,
        "parent_journal_id": parent_journal_id,
        "device": key,
        "role": eff_role,
        "owner": owner,
        "generation": int(generation),
        "mode": mode,
        "status": "open",
        "device_identity": ident,
        "boot_id": eff_boot,
        "authority_host": authority_host or _local_host_id(),
        "created_at": _iso_utc(now),
        "created_at_epoch": now,
        "updated_at": _iso_utc(now),
        "updated_at_epoch": now,
        "finalization_started_at": None,
        "wait_restore_reason": None,
        "in_flight_mutations": 0,
        "mutations": [],
        "owned_processes": [],
        "owned_files": [],
    }
    # Lets this host finish its own journal after a hostname change; see `_record_authority_matches`.
    if (fingerprint := _fingerprint_for(authority_host)) is not None:
        record["host_fingerprint"] = fingerprint
    target = (
        child_journal_path_for(resolved, key, jid)
        if mode == "child"
        else journal_path_for(resolved, key)
    )
    _write_json_atomic(target, record)
    return record


def get_active_journal(
    device: str,
    *,
    lock_dir: str | Path | None = None,
    journal_id: str | None = None,
) -> dict[str, Any] | None:
    """Return the active journal dict for `device` (or matching `journal_id`), else `None`."""
    from .lock import _read_json_nofollow, _sanitize_key, resolve_lock_dir

    key = _sanitize_key(device)
    resolved = resolve_lock_dir(lock_dir)
    path = _find_journal_path_by_id(resolved, key, journal_id)
    if path is None:
        return None
    return _read_json_nofollow(path)


def _touch_journal(journal: dict[str, Any]) -> None:
    from .lock import _iso_utc

    now = time.time()
    journal["updated_at"] = _iso_utc(now)
    journal["updated_at_epoch"] = now


def _resolve_target_journal_for_write(
    resolved: Path,
    key: str,
    *,
    journal_id: str | None,
    env: Mapping[str, str],
) -> tuple[Path, dict[str, Any]]:
    from .lock import LockError, _read_json_nofollow

    eff_jid = journal_id if journal_id is not None else (env.get(ENV_SESSION_JOURNAL_ID) or "").strip() or None
    if eff_jid is not None:
        jpath = _find_journal_path_by_id(resolved, key, eff_jid)
        if jpath is None:
            raise _d6_journal_refusal(
                "journal_required",
                f"session journal {eff_jid!r} for device {key} not found",
            )
    else:
        # Prefer the newest open child journal if one is active, else outer journal.
        active = list_journal_paths(resolved, key)
        if not active:
            raise _d6_journal_refusal(
                "journal_required",
                f"no open session journal for device {key}; covered mutation refused",
            )
        jpath, _ = active[0]
    jdata = _read_json_nofollow(jpath)
    if jdata is None:
        raise _d6_journal_refusal(
            "journal_required",
            f"session journal missing for device {key}; covered mutation refused",
        )
    status = str(jdata.get("status") or "")
    if status == "wait_restore":
        raise OwnerHandoff(
            WAIT_RESTORE,
            device=key,
            explanation=str(jdata.get("wait_restore_reason") or "Journal requires recovery before new mutations."),
            details={"journal_id": jdata.get("journal_id")},
        )
    if status == "finalizing":
        raise LockError(
            f"session journal for device {key} is finalizing; rejecting new mutation",
            reason="journal_finalizing",
            retryable=False,
        )
    if status != "open":
        raise _d6_journal_refusal(
            "journal_required",
            f"session journal for device {key} is not open (status={status!r})",
        )
    return jpath, jdata


def record_owned_process(
    device: str,
    *,
    pid: int,
    name: str,
    kind: str = "device",
    pgid: int | None = None,
    boot_id: str | None = None,
    process_start_token: str | None = None,
    verified: bool = True,
    owner: str | None = None,
    token: str | None = None,
    generation: int | None = None,
    journal_id: str | None = None,
    lock_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Durably record a verified session-owned process in the open journal."""
    from .lock import (
        LockError,
        _ensure_lock_dir,
        _mutex,
        _paths_for,
        _read_env_credentials,
        _read_json_nofollow,
        _sanitize_key,
        _write_json_atomic,
        resolve_lock_dir,
    )

    if kind not in ("host", "device"):
        raise ValueError(f"invalid process kind {kind!r}")
    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    eff_env = os.environ if env is None else env
    env_tok, env_gen, env_owner, _ = _read_env_credentials(key, eff_env)
    eff_tok = token if token is not None else env_tok
    eff_gen = generation if generation is not None else env_gen
    eff_owner = owner if owner is not None else env_owner

    meta_path, mutex_path, _exec_path, _q_path = _paths_for(resolved, key)
    with _mutex(mutex_path):
        lock_data = _read_json_nofollow(meta_path)
        _validate_lease_for_journal(key, lock_data, owner=eff_owner, token=eff_tok, generation=eff_gen)
        jpath, jdata = _resolve_target_journal_for_write(resolved, key, journal_id=journal_id, env=eff_env)
        if int(jdata.get("generation") or -1) != int((lock_data or {}).get("generation") or -2):
            raise LockError("journal generation mismatch", reason="generation_mismatch", retryable=False)
        entry = {
            "pid": int(pid),
            "pgid": int(pgid) if pgid is not None else int(pid),
            "kind": kind,
            "name": redact_text(str(name)),
            "boot_id": str(boot_id if boot_id is not None else jdata.get("boot_id") or ""),
            "process_start_token": str(process_start_token) if process_start_token else None,
            "verified": bool(verified),
            "stopped": False,
            "recorded_at_epoch": time.time(),
            "restore_note": None,
        }
        jdata.setdefault("owned_processes", []).append(entry)
        _touch_journal(jdata)
        _write_json_atomic(jpath, jdata)
        return entry


def record_owned_file(
    device: str,
    *,
    path: str,
    scope: str = "device",
    sha256: str | None = None,
    owner: str | None = None,
    token: str | None = None,
    generation: int | None = None,
    journal_id: str | None = None,
    lock_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Durably record a run-owned file path so teardown removes ONLY recorded files."""
    from .lock import (
        LockError,
        _ensure_lock_dir,
        _mutex,
        _paths_for,
        _read_env_credentials,
        _read_json_nofollow,
        _sanitize_key,
        _write_json_atomic,
        resolve_lock_dir,
    )

    if scope not in ("device", "host"):
        raise ValueError(f"invalid file scope {scope!r}")
    if not _is_safe_owned_file_path(path, scope):
        raise LockError(
            f"refusing unsafe or broad owned file path {path!r} (scope={scope})",
            reason="unsafe_path",
            retryable=False,
            exit_code=3,
        )
    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    eff_env = os.environ if env is None else env
    env_tok, env_gen, env_owner, _ = _read_env_credentials(key, eff_env)
    eff_tok = token if token is not None else env_tok
    eff_gen = generation if generation is not None else env_gen
    eff_owner = owner if owner is not None else env_owner

    meta_path, mutex_path, _exec_path, _q_path = _paths_for(resolved, key)
    with _mutex(mutex_path):
        lock_data = _read_json_nofollow(meta_path)
        _validate_lease_for_journal(key, lock_data, owner=eff_owner, token=eff_tok, generation=eff_gen)
        jpath, jdata = _resolve_target_journal_for_write(resolved, key, journal_id=journal_id, env=eff_env)
        if int(jdata.get("generation") or -1) != int((lock_data or {}).get("generation") or -2):
            raise LockError("journal generation mismatch", reason="generation_mismatch", retryable=False)
        entry = {
            "path": str(path),
            "scope": scope,
            "sha256": str(sha256) if sha256 else None,
            "boot_id": str(jdata.get("boot_id") or ""),
            "removed": False,
            "recorded_at_epoch": time.time(),
            "restore_note": None,
        }
        jdata.setdefault("owned_files", []).append(entry)
        _touch_journal(jdata)
        _write_json_atomic(jpath, jdata)
        return entry


def apply_journaled_mutation(
    adb: Any,
    kind: str,
    intended_value: Any,
    *,
    device: str | None = None,
    owner: str | None = None,
    token: str | None = None,
    generation: int | None = None,
    journal_id: str | None = None,
    lock_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    restorable: bool = True,
    min_free_bytes: int = DEFAULT_MIN_FREE_STORAGE_BYTES,
    max_battery_temp_c: float = DEFAULT_MAX_BATTERY_TEMP_C,
    max_thermal_status: int = DEFAULT_MAX_THERMAL_STATUS,
    storage_probe: Callable[[], int | None] | None = None,
    thermal_probe: Callable[[], Mapping[str, Any] | None] | None = None,
    value_reader: Callable[[Any, MutationSpec], str | None] | None = None,
    value_writer: Callable[[Any, MutationSpec, str], None] | None = None,
    after_pending_hook: Callable[[dict[str, Any]], None] | None = None,
    after_write_hook: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Execute one typed covered mutation under the active lease and open session journal.

    Durably writes `state="pending"` (fsync + atomic replace) BEFORE touching the device,
    then separately marks `state="applied"` after the device write succeeds.
    """
    from .lock import (
        LockError,
        _ensure_lock_dir,
        _mutex,
        _paths_for,
        _read_env_credentials,
        _read_json_nofollow,
        _sanitize_key,
        _write_json_atomic,
        device_lock_key,
        resolve_lock_dir,
    )

    spec = MUTATION_SPECS.get(kind)
    if spec is None:
        raise LockError(
            f"unsupported covered mutation kind {kind!r}",
            reason="unsupported_mutation",
            retryable=False,
            exit_code=2,
        )
    if not restorable:
        raise LockError(
            f"refusing non-restorable mutation {kind!r}",
            reason="non_restorable",
            retryable=False,
            next_action="only restorable mutations are permitted under session journals",
            exit_code=3,
        )
    try:
        validated_value = spec.validator(str(intended_value))
    except ValueError as exc:
        raise LockError(str(exc), reason="invalid_value", retryable=False, exit_code=2) from None

    key = _sanitize_key(device) if device else device_lock_key(adb)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    eff_env = os.environ if env is None else env
    env_tok, env_gen, env_owner, _ = _read_env_credentials(key, eff_env)
    eff_tok = token if token is not None else env_tok
    eff_gen = generation if generation is not None else env_gen
    eff_owner = owner if owner is not None else env_owner
    if eff_tok is None:
        from .lock import _ACTIVE_GUARD_TOKEN

        ctx_tok = _ACTIVE_GUARD_TOKEN.get()
        if ctx_tok is not None and ctx_tok[0] == key and (eff_gen is None or int(eff_gen) == ctx_tok[1]):
            eff_tok = ctx_tok[2]
            eff_gen = ctx_tok[1]

    reader = value_reader or _read_setting_value
    writer = value_writer or _write_setting_value

    meta_path, mutex_path, _exec_path, quarantine_path = _paths_for(resolved, key)

    # Phase 1: Validate lease + journal under authority mutex, preflight, and write pending intent.
    op_id = f"op-{secrets.token_hex(6)}"
    jpath: Path | None = None
    in_flight_marked = False
    try:
        with _mutex(mutex_path):
            quarantine = _read_json_nofollow(quarantine_path)
            if quarantine and quarantine.get("quarantined") is not False:
                raise LockError(
                    f"device {key} is quarantined; refusing mutation {kind!r}",
                    reason="quarantined",
                    retryable=False,
                )
            lock_data = _read_json_nofollow(meta_path)
            valid_lock = _validate_lease_for_journal(
                key, lock_data, owner=eff_owner, token=eff_tok, generation=eff_gen
            )
            jpath, jdata = _resolve_target_journal_for_write(
                resolved, key, journal_id=journal_id, env=eff_env
            )
            if int(jdata.get("generation") or -1) != int(valid_lock.get("generation") or -2):
                raise LockError(
                    f"journal generation mismatch for device {key}",
                    reason="generation_mismatch",
                    retryable=False,
                )

            # Preflight storage & thermal limits before reading/mutating.
            preflight_storage_and_thermal(
                adb,
                min_free_bytes=min_free_bytes,
                max_battery_temp_c=max_battery_temp_c,
                max_thermal_status=max_thermal_status,
                storage_probe=storage_probe,
                thermal_probe=thermal_probe,
            )

            original_value = reader(adb, spec)
            if original_value is None or not str(original_value).strip():
                raise LockError(
                    f"cannot read original value for {kind!r}; refusing non-restorable mutation",
                    reason="non_restorable",
                    retryable=False,
                    next_action="confirm device connectivity and setting readability before mutating",
                    exit_code=3,
                )
            orig_str = str(original_value).strip()
            ident_now = read_device_identity(adb, device_key=key)
            expected_hw = str((jdata.get("device_identity") or {}).get("hardware_id") or "")
            if expected_hw and ident_now["hardware_id"] and ident_now["hardware_id"] != expected_hw:
                raise OwnerHandoff(
                    WAIT_RESTORE,
                    device=key,
                    explanation="Connected device identity does not match the active session journal.",
                    details={"journal_id": jdata.get("journal_id")},
                )
            if not jdata.get("boot_id") and ident_now["boot_id"]:
                jdata["boot_id"] = ident_now["boot_id"]
            if not expected_hw and ident_now["hardware_id"]:
                jdata.setdefault("device_identity", {})["hardware_id"] = ident_now["hardware_id"]

            mutations = jdata.setdefault("mutations", [])
            seq = len(mutations) + 1
            now = time.time()
            mut_entry: dict[str, Any] = {
                "seq": seq,
                "op_id": op_id,
                "kind": spec.kind,
                "setting_ref": {"namespace": spec.namespace, "key": spec.key},
                "original_value": orig_str,
                "intended_value": validated_value,
                "applied_value": None,
                "persistent_across_reboot": spec.persistent_across_reboot,
                "restorable": True,
                "device_identity": dict(jdata.get("device_identity") or {}),
                "boot_id": ident_now["boot_id"] or str(jdata.get("boot_id") or ""),
                "generation": int(valid_lock.get("generation") or 0),
                "state": "pending",
                "recorded_at_epoch": now,
                "completed_at_epoch": None,
                "restore_note": None,
            }
            mutations.append(mut_entry)
            jdata["in_flight_mutations"] = int(jdata.get("in_flight_mutations") or 0) + 1
            _touch_journal(jdata)
            _write_json_atomic(jpath, jdata)
            in_flight_marked = True

        if after_pending_hook is not None:
            after_pending_hook(dict(mut_entry))

        # Phase 2: Execute device-side mutation outside mutex so finalization can detect & drain cleanly.
        writer(adb, spec, validated_value)

        if after_write_hook is not None:
            after_write_hook(dict(mut_entry))

        # Phase 3: Durably record completion separately.
        with _mutex(mutex_path):
            jdata = _read_json_nofollow(jpath)
            if jdata is None:
                raise LockError(f"session journal vanished during mutation {op_id}", reason="journal_corrupt")
            for entry in jdata.get("mutations", []):
                if entry.get("op_id") == op_id:
                    entry["state"] = "applied"
                    entry["applied_value"] = validated_value
                    entry["completed_at_epoch"] = time.time()
                    mut_entry = dict(entry)
                    break
            jdata["in_flight_mutations"] = max(0, int(jdata.get("in_flight_mutations") or 1) - 1)
            _touch_journal(jdata)
            _write_json_atomic(jpath, jdata)
            in_flight_marked = False
        return mut_entry
    except BaseException:
        if in_flight_marked and jpath is not None:
            # Decrement in-flight counter while keeping state="pending" for safe recovery detection!
            try:
                with _mutex(mutex_path):
                    jdata = _read_json_nofollow(jpath)
                    if jdata is not None:
                        jdata["in_flight_mutations"] = max(0, int(jdata.get("in_flight_mutations") or 1) - 1)
                        _touch_journal(jdata)
                        _write_json_atomic(jpath, jdata)
            except Exception:
                pass
        raise


def set_music_volume(adb: Any, level: int, **kwargs: Any) -> dict[str, Any]:
    return apply_journaled_mutation(adb, "music_volume", int(level), **kwargs)


def set_music_mute(adb: Any, muted: bool, **kwargs: Any) -> dict[str, Any]:
    return apply_journaled_mutation(adb, "music_mute", "1" if muted else "0", **kwargs)


def set_brightness(adb: Any, level: int, **kwargs: Any) -> dict[str, Any]:
    return apply_journaled_mutation(adb, "brightness", int(level), **kwargs)


def set_brightness_mode(adb: Any, mode: int | str, **kwargs: Any) -> dict[str, Any]:
    return apply_journaled_mutation(adb, "brightness_mode", str(mode), **kwargs)


def set_rotation(
    adb: Any,
    *,
    auto_rotate: bool | None = None,
    user_rotation: int | None = None,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    if auto_rotate is not None:
        results.append(
            apply_journaled_mutation(
                adb, "accelerometer_rotation", "1" if auto_rotate else "0", **kwargs
            )
        )
    if user_rotation is not None:
        results.append(
            apply_journaled_mutation(adb, "user_rotation", int(user_rotation), **kwargs)
        )
    return results


def set_stay_awake(adb: Any, mode: int | str, **kwargs: Any) -> dict[str, Any]:
    return apply_journaled_mutation(adb, "stay_awake", str(mode), **kwargs)


def set_wake(adb: Any, awake: bool, **kwargs: Any) -> dict[str, Any]:
    return apply_journaled_mutation(adb, "wake", "Awake" if awake else "Asleep", **kwargs)


class _ReadOnlyShell:
    """Shell handle that forwards only the exact observation commands, whatever the device role."""

    def __init__(self, adb: Any) -> None:
        from .faults import _DEVFREQ_PROBE

        self._adb = adb
        self._allowed = {argv for targets in _STATE_CHECK_ARGV.values() for argv in targets.values() if argv}
        self._allowed |= {(_DEVFREQ_PROBE + "; true",), ("cat", "/proc/pvr/gpu00/debug_dump")}

    def shell(self, *args: str, timeout: float = 15) -> str:
        from .lock import LockError

        if args not in self._allowed:
            raise LockError(
                "state checks only observe the device; refusing any other command",
                reason="mutation_refused",
                retryable=False,
                exit_code=3,
            )
        return self._adb.shell(*args, timeout=timeout)


def _observe_gpu_health(shell: _ReadOnlyShell) -> tuple[str, str | None]:
    from .faults import check_stuck_gpu

    report = check_stuck_gpu(shell, samples=_GPU_HEALTH_SAMPLES, interval_s=_GPU_HEALTH_INTERVAL_S)
    if report["wedged"]:
        return _OBSERVED, "wedged"
    samples = report["gpu_samples"]
    freq_proven = len(samples) == _GPU_HEALTH_SAMPLES and all(
        s.get("cur_freq") is not None and s.get("max_freq") for s in samples
    )
    # "No fault found" is not health when the probes could not read anything.
    if freq_proven or report["pvr"].get("readable"):
        return _OBSERVED, "healthy"
    return STATE_UNVERIFIABLE, None


def _observe_state(adb: Any, check: StateCheck) -> tuple[str, str | None]:
    """Return `("observed", value)`, or `("unverifiable" | "unsupported", None)`. `""` means unset."""
    if adb is None or not hasattr(adb, "shell"):
        return STATE_UNVERIFIABLE, None
    shell = _ReadOnlyShell(adb)
    try:
        if check.category == "gpu_health":
            return _observe_gpu_health(shell)
        text = (shell.shell(*check.argv, timeout=10) or "").strip()
    except Exception as exc:
        return (STATE_UNSUPPORTED if _STATE_UNSUPPORTED_RE.search(str(exc)) else STATE_UNVERIFIABLE), None
    if _STATE_UNSUPPORTED_RE.search(text):
        return STATE_UNSUPPORTED, None

    if check.category == "screen_lock_observation":
        showing = set(_KEYGUARD_SHOWING_RE.findall(text))
        if len(showing) != 1:
            return (STATE_UNVERIFIABLE if showing else STATE_UNSUPPORTED), None
        return _OBSERVED, "locked" if showing == {"true"} else "unlocked"
    if check.category == "hud_env_absence":
        keys = {line.partition("=")[0] for line in text.splitlines() if "=" in line}
        if "PATH" not in keys:
            return STATE_UNVERIFIABLE, None
        return _OBSERVED, "present" if check.target in keys else "absent"
    if check.category == "debug_gpu_props":
        return _OBSERVED, text
    if check.category == "driver_binding_identity":
        return (_OBSERVED, text) if text else (STATE_UNSUPPORTED, None)
    # `settings get` prints `null` for an unset key, so empty output is not a value.
    if not text:
        return STATE_UNVERIFIABLE, None
    if text == "null":
        return (STATE_UNSUPPORTED, None) if check.category == "audio_volume" else (_OBSERVED, "")
    return _OBSERVED, text


def _load_state_checks(jdata: Mapping[str, Any]) -> list[tuple[dict[str, Any], StateCheck]]:
    """Revalidate journaled checks against the allowlist; raises `ValueError` when any is malformed."""
    entries = jdata.get("state_checks", [])
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise ValueError("journaled state checks are malformed")
    return [
        (e, StateCheck(e.get("check_id"), e.get("category"), e.get("target"), e.get("required")))  # type: ignore[arg-type]
        for e in entries
    ]


def _evaluate_state_checks(adb: Any, checks: Sequence[tuple[dict[str, Any], StateCheck]]) -> list[StateResult]:
    results: list[StateResult] = []
    for entry, check in checks:
        status = entry.get("baseline_status")
        if status == _OBSERVED:
            status, live = _observe_state(adb, check)
            if status == _OBSERVED:
                expected = _REQUIRED_STATE.get(check.category, entry.get("baseline_value"))
                status = STATE_RESTORED if live == expected else STATE_DRIFTED
        elif status != STATE_UNSUPPORTED:
            status = STATE_UNVERIFIABLE
        results.append(StateResult(check.check_id, check.category, check.required, status))
    return results


def _state_check_handoff(key: str, jdata: Mapping[str, Any], results: Sequence[StateResult]) -> OwnerHandoff | None:
    """Return the exit-20 handoff for incomplete required checks, or `None` when proof is complete."""
    blocked = [r for r in results if r.blocks_completion]
    if not blocked:
        return None
    # A required screen check starts unlocked, so drift means the screen is locked now.
    locked = any(r.category == "screen_lock_observation" and r.status == STATE_DRIFTED for r in blocked)
    listing = ", ".join(f"{r.check_id} {r.category}={r.status}" for r in blocked)
    return OwnerHandoff(
        WAIT_UNLOCK if locked else WAIT_RESTORE,
        device=key,
        explanation=f"Required state check(s) are not restored: {listing}. Baselines are in the private journal.",
        resume_instruction=(
            f"Unlock device '{key}' by hand, then retry the same command, or run "
            f"`phonelab lock reconcile --device-key {key} --owner <owner> --reason \"verified state\"` "
            f"if the lease has ended."
        )
        if locked
        else None,
        details={
            "journal_id": jdata.get("journal_id"),
            "role": jdata.get("role"),
            "blocked_checks": [r.to_record() for r in blocked],
        },
    )


def _refuse_unusable_baselines(
    key: str,
    checks: Sequence[StateCheck],
    observed: Sequence[tuple[str, str | None]],
    *,
    details: Mapping[str, Any],
) -> None:
    """Raise when a required check is locked, unreadable, or already in a bad state."""
    from .lock import LockError

    for check, (status, value) in zip(checks, observed):
        if not check.required:
            continue
        if check.category == "screen_lock_observation" and value == "locked":
            raise OwnerHandoff(WAIT_UNLOCK, device=key, details=dict(details))
        if status != _OBSERVED or value != _REQUIRED_STATE.get(check.category, value):
            raise LockError(
                f"required {check.category} check has no usable baseline "
                f"({status if status != _OBSERVED else STATE_DRIFTED})",
                reason="state_check_baseline",
                retryable=False,
                exit_code=3,
            )


def require_state_preconditions(device: str, checks: Sequence[StateCheck], *, adb: Any) -> list[dict[str, Any]]:
    """Observe checks once as a start gate, without journaling them, and return redacted outcomes.

    Refuses exactly what `record_state_checks` refuses. `met` means the check was readable and not in a
    known bad state; categories without a fixed good state have nothing to compare with yet.
    """
    from .lock import _sanitize_key

    key = _sanitize_key(device)
    observed = [_observe_state(adb, check) for check in checks]
    _refuse_unusable_baselines(key, checks, observed, details={})
    return [
        {
            "check_id": check.check_id,
            "category": check.category,
            "required": check.required,
            "met": status == _OBSERVED
            and value == _REQUIRED_STATE.get(check.category, value)
            and not (check.category == "screen_lock_observation" and value == "locked"),
        }
        for check, (status, value) in zip(checks, observed)
    ]


def record_workflow_verdict(
    device: str,
    verdict: str,
    *,
    owner: str,
    token: str,
    generation: int,
    journal_id: str,
    lock_dir: str | Path | None = None,
) -> None:
    """Durably note how a workflow ended before cleanup, so a retained journal still says why."""
    from .lock import _ensure_lock_dir, _mutex, _paths_for, _read_json_nofollow, _sanitize_key
    from .lock import _write_json_atomic, resolve_lock_dir

    if verdict not in VALID_WORKFLOW_VERDICTS:
        raise ValueError(f"workflow verdict must be one of {VALID_WORKFLOW_VERDICTS}")
    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    meta_path, mutex_path, _exec_path, _q_path = _paths_for(resolved, key)
    with _mutex(mutex_path):
        _validate_lease_for_journal(
            key, _read_json_nofollow(meta_path), owner=owner, token=token, generation=generation
        )
        jpath, jdata = _resolve_target_journal_for_write(resolved, key, journal_id=journal_id, env={})
        jdata["workflow_verdict"] = verdict
        _touch_journal(jdata)
        _write_json_atomic(jpath, jdata)


def attach_stage_checkpoint(
    device: str,
    checkpoint: StageCheckpoint,
    *,
    owner: str,
    token: str,
    generation: int,
    journal_id: str,
    lock_dir: str | Path | None = None,
) -> None:
    """Add or replace one stage's checkpoint in an open session journal, so a retained journal shows progress."""
    from .lock import _ensure_lock_dir, _mutex, _paths_for, _read_json_nofollow, _sanitize_key
    from .lock import _write_json_atomic, resolve_lock_dir

    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    meta_path, mutex_path, _exec_path, _q_path = _paths_for(resolved, key)
    with _mutex(mutex_path):
        _validate_lease_for_journal(
            key, _read_json_nofollow(meta_path), owner=owner, token=token, generation=generation
        )
        jpath, jdata = _resolve_target_journal_for_write(resolved, key, journal_id=journal_id, env={})
        kept = [c for c in journal_stage_checkpoints(jdata) if c.stage_index != checkpoint.stage_index]
        jdata["checkpoints"] = [c.to_record() for c in sorted([*kept, checkpoint], key=lambda c: c.stage_index)]
        _touch_journal(jdata)
        _write_json_atomic(jpath, jdata)


def journal_stage_checkpoints(jdata: Mapping[str, Any]) -> list[StageCheckpoint]:
    """Return a journal's stage checkpoints; a journal written before checkpoints existed has none."""
    records = jdata.get("checkpoints", [])
    try:
        if not isinstance(records, list):
            raise ValueError("checkpoints must be a list")
        return [StageCheckpoint.from_record(record) for record in records]
    except ValueError as exc:
        raise _checkpoint_refusal("checkpoint_corrupt", f"journaled stage checkpoints are malformed: {exc}") from None


def record_state_checks(
    device: str,
    specs: Sequence[Mapping[str, Any]],
    *,
    adb: Any,
    owner: str | None = None,
    token: str | None = None,
    generation: int | None = None,
    journal_id: str | None = None,
    lock_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Observe and journal baselines for allowlisted checks, before the session changes those settings.

    A required check is refused when its baseline is unreadable or already bad, because it could never
    complete. Returns the check records without baselines.
    """
    from .lock import (
        LockError,
        _ensure_lock_dir,
        _mutex,
        _paths_for,
        _read_env_credentials,
        _read_json_nofollow,
        _sanitize_key,
        _write_json_atomic,
        resolve_lock_dir,
    )

    def _refuse(message: str, reason: str, exit_code: int) -> LockError:
        return LockError(message, reason=reason, retryable=False, exit_code=exit_code)

    if isinstance(specs, (str, bytes, Mapping)) or not isinstance(specs, Sequence) or not specs:
        raise _refuse("state checks must be a non-empty list of specs", "invalid_state_check", 2)
    if len(specs) > MAX_STATE_CHECKS:
        raise _refuse(f"at most {MAX_STATE_CHECKS} state checks are allowed", "invalid_state_check", 2)
    try:
        checks = [StateCheck.from_spec(spec, check_id=f"sc-{i}") for i, spec in enumerate(specs, 1)]
    except ValueError as exc:
        raise _refuse(str(exc), "invalid_state_check", 2) from None

    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    eff_env = os.environ if env is None else env
    env_tok, env_gen, env_owner, _ = _read_env_credentials(key, eff_env)
    eff_tok = token if token is not None else env_tok
    eff_gen = generation if generation is not None else env_gen
    eff_owner = owner if owner is not None else env_owner
    meta_path, mutex_path, _exec_path, _q_path = _paths_for(resolved, key)

    def _validated_journal(jid: str | None) -> tuple[Path, dict[str, Any], int]:
        lock_data = _read_json_nofollow(meta_path)
        _validate_lease_for_journal(key, lock_data, owner=eff_owner, token=eff_tok, generation=eff_gen)
        jpath, jdata = _resolve_target_journal_for_write(resolved, key, journal_id=jid, env=eff_env)
        if int(jdata.get("generation") or -1) != int((lock_data or {}).get("generation") or -2):
            raise _refuse("journal generation mismatch", "generation_mismatch", 4)
        try:
            existing = _load_state_checks(jdata)
        except ValueError as exc:
            raise _refuse(str(exc), "journal_corrupt", 4) from None
        if len(existing) + len(checks) > MAX_STATE_CHECKS:
            raise _refuse(f"at most {MAX_STATE_CHECKS} state checks are allowed", "invalid_state_check", 2)
        names = [(c.category, c.target) for _e, c in existing] + [(c.category, c.target) for c in checks]
        if len(set(names)) != len(names):
            raise _refuse("state check is already recorded; its first baseline is kept", "invalid_state_check", 2)
        mutated = {
            (ref.get("namespace"), ref.get("key"))
            for ref in (m.get("setting_ref") or {} for m in jdata.get("mutations") or [])
        }
        if any(c.argv[:2] == ("settings", "get") and c.argv[2:] in mutated for c in checks):
            raise _refuse(
                "this session already changed a checked setting; record state checks before mutating",
                "baseline_after_mutation",
                3,
            )
        return jpath, jdata, len(existing)

    with _mutex(mutex_path):
        _jpath, jdata, _count = _validated_journal(journal_id)
    jid = str(jdata.get("journal_id") or "")

    # Observe outside the mutex: the GPU probe takes seconds and must not hold up lease heartbeats.
    hardware_id = read_device_identity(adb, device_key=key)["hardware_id"]
    expected_hw = str((jdata.get("device_identity") or {}).get("hardware_id") or "")
    if expected_hw and hardware_id != expected_hw:
        raise OwnerHandoff(
            WAIT_RESTORE,
            device=key,
            explanation="Connected device identity does not match the active session journal.",
            details={"journal_id": jid},
        )
    baselines = [_observe_state(adb, check) for check in checks]
    _refuse_unusable_baselines(key, checks, baselines, details={"journal_id": jid, "role": jdata.get("role")})

    with _mutex(mutex_path):
        # Revalidate: a mutation or finalization may have started while observing.
        jpath, jdata, count = _validated_journal(jid)
        records: list[dict[str, Any]] = []
        for offset, (check, (status, value)) in enumerate(zip(checks, baselines), 1):
            record = replace(check, check_id=f"sc-{count + offset}").to_record()
            records.append(record)
            jdata.setdefault("state_checks", []).append(
                {**record, "baseline_status": status, "baseline_value": value, "status": None}
            )
        if not expected_hw and hardware_id:
            jdata.setdefault("device_identity", {})["hardware_id"] = hardware_id
        _touch_journal(jdata)
        _write_json_atomic(jpath, jdata)
    return records


def complete_state_checks(
    device: str,
    *,
    adb: Any,
    journal_id: str | None = None,
    lock_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Proof gate: re-observe journaled checks and return redacted results.

    Raises `OwnerHandoff` (exit 20) unless every required check is `restored`. Never writes to the
    device or the journal; `finalize_journal` applies the same gate during teardown and recovery.
    """
    from .lock import LockError, _sanitize_key, resolve_lock_dir

    key = _sanitize_key(device)
    eff_env = os.environ if env is None else env
    # Pick the journal the way `record_state_checks` does, so a nested run never checks its outer session.
    jid = journal_id or (eff_env.get(ENV_SESSION_JOURNAL_ID) or "").strip() or None
    if jid is not None:
        jdata = get_active_journal(key, lock_dir=lock_dir, journal_id=jid)
    else:
        active = list_journal_paths(resolve_lock_dir(lock_dir), key)
        jdata = active[0][1] if active else None
    if jdata is None or not jdata.get("state_checks"):
        raise _d6_journal_refusal("journal_required", f"no journaled state checks for device {key}; nothing is proven")
    try:
        checks = _load_state_checks(jdata)
    except ValueError as exc:
        raise LockError(str(exc), reason="journal_corrupt", retryable=False) from None
    expected_hw = str((jdata.get("device_identity") or {}).get("hardware_id") or "")
    if expected_hw and read_device_identity(adb, device_key=key)["hardware_id"] != expected_hw:
        adb = None  # The wrong device proves nothing: every check becomes unverifiable.
    results = _evaluate_state_checks(adb, checks)
    handoff = _state_check_handoff(key, jdata, results)
    if handoff is not None:
        raise handoff
    return [r.to_record() for r in results]


def _remove_owned_file(
    entry: dict[str, Any],
    adb: Any,
    *,
    file_remover: Callable[[dict[str, Any], Any], bool] | None = None,
) -> tuple[bool, str]:
    path = str(entry.get("path") or "")
    scope = str(entry.get("scope") or "device")
    if not _is_safe_owned_file_path(path, scope):
        return False, "unsafe_path"
    if file_remover is not None:
        try:
            ok = bool(file_remover(entry, adb))
            return (True, "removed") if ok else (False, "remove_failed")
        except Exception as exc:
            return False, f"remove_error:{redact_text(str(exc))[:120]}"
    if scope == "host":
        p = Path(path)
        if p.is_symlink():
            return False, "symlink_refused"
        if not p.exists():
            return True, "already_absent"
        expected_sha = entry.get("sha256")
        if expected_sha:
            try:
                actual_sha = hashlib.sha256(p.read_bytes()).hexdigest()
            except OSError:
                return False, "hash_unreadable"
            if actual_sha != expected_sha:
                return True, "skipped_owner_modified"
        try:
            p.unlink(missing_ok=True)
            return True, "removed"
        except OSError as exc:
            return False, f"unlink_error:{exc.strerror}"
    if adb is None or not hasattr(adb, "shell"):
        return False, "device_unavailable"
    try:
        # Quote safely via single-quote POSIX escaping for literal removal only (no globs).
        quoted = "'" + path.replace("'", "'\"'\"'") + "'"
        adb.shell(f"rm -f -- {quoted}", timeout=10)
        return True, "removed"
    except Exception as exc:
        return False, f"device_rm_failed:{redact_text(str(exc))[:120]}"


def _stop_owned_process(
    entry: dict[str, Any],
    adb: Any,
    *,
    current_boot_id: str,
    process_stopper: Callable[[dict[str, Any], Any], bool] | None = None,
) -> tuple[bool, str]:
    from .lock import _is_same_host_pid_alive

    if entry.get("stopped"):
        return True, str(entry.get("restore_note") or "already_stopped")
    if not entry.get("verified"):
        return False, "unverified_process_ownership"
    rec_boot = str(entry.get("boot_id") or "")
    kind = str(entry.get("kind") or "device")
    if kind == "device":
        if rec_boot and current_boot_id and current_boot_id != rec_boot:
            return True, "invalidated_by_reboot"
        if rec_boot and not current_boot_id:
            return False, "boot_id_unreadable"
    pid = int(entry.get("pid") or 0)
    if pid <= 0:
        return True, "invalid_pid_skipped"
    if process_stopper is not None:
        try:
            ok = bool(process_stopper(entry, adb))
            return (True, "stopped") if ok else (False, "stop_failed")
        except Exception as exc:
            return False, f"stop_error:{redact_text(str(exc))[:120]}"
    if kind == "host":
        tok = entry.get("process_start_token")
        if not _is_same_host_pid_alive(pid, str(tok) if tok else None):
            return True, "already_exited"
        return False, "host_process_still_alive"
    if adb is None or not hasattr(adb, "shell"):
        return False, "device_unavailable"
    try:
        adb.shell("kill", "-TERM", str(pid), timeout=10)
        return True, "stopped"
    except Exception as exc:
        return False, f"device_kill_failed:{redact_text(str(exc))[:120]}"


def finalize_journal(
    device: str,
    *,
    lock_dir: str | Path | None = None,
    journal_id: str | None = None,
    adb: Any = None,
    recovery_mode: bool = False,
    drain_timeout_s: float = DEFAULT_DRAIN_TIMEOUT_S,
    require_confirmed_identity: bool = True,
    value_reader: Callable[[Any, MutationSpec], str | None] | None = None,
    value_writer: Callable[[Any, MutationSpec, str], None] | None = None,
    process_stopper: Callable[[dict[str, Any], Any], bool] | None = None,
    file_remover: Callable[[dict[str, Any], Any], bool] | None = None,
    identity_probe: Callable[[Any], Mapping[str, Any]] | None = None,
    is_safe_inactive: Callable[[], bool] | None = None,
    local_host: str | None = None,
    confirmation_attempts: int = MAX_CONFIRMATION_ATTEMPTS,
) -> dict[str, Any]:
    """Serialize finalization against in-flight mutations and restore with owner-edit protection.

    Raises `OwnerHandoff(WAIT_RESTORE)` (exit 20) and retains the journal on disk whenever
    recovery is incomplete or uncertain. NEVER silently drops an unresolved journal.
    """
    from .lock import (
        LockError,
        _assert_not_symlink,
        _record_authority_matches,
        _ensure_lock_dir,
        _iso_utc,
        _mutex,
        _paths_for,
        _read_json_nofollow,
        _sanitize_key,
        _write_json_atomic,
        resolve_lock_dir,
    )

    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    _meta_path, mutex_path, _exec_path, _q_path = _paths_for(resolved, key)
    reader = value_reader or _read_setting_value
    writer = value_writer or _write_setting_value

    # Step 1: Mark journal finalizing under authority mutex so new mutations are rejected immediately.
    with _mutex(mutex_path):
        jpath = _find_journal_path_by_id(resolved, key, journal_id)
        if jpath is None:
            return {"ok": True, "device": key, "finalized": False, "reason": "no_journal"}
        jdata = _read_json_nofollow(jpath)
        if jdata is None or jdata.get("status") == "finalized":
            return {"ok": True, "device": key, "finalized": False, "reason": "already_finalized"}

        # D3 authority host check before touching journal or device.
        j_auth = str(jdata.get("authority_host") or "")
        if not _record_authority_matches(jdata, lock_root=resolved, local_host=local_host):
            raise LockError(
                f"authority conflict: journal belongs to host {j_auth!r}",
                reason="authority_conflict",
                retryable=False,
            )

        # Refuse finalizing an outer journal while unresolved child journals remain.
        if jdata.get("mode") != "child":
            all_active = list_journal_paths(resolved, key)
            child_active = [d for _p, d in all_active if d.get("mode") == "child"]
            if child_active:
                raise OwnerHandoff(
                    WAIT_RESTORE,
                    device=key,
                    explanation="Unresolved child journal(s) must be finalized before the outer session journal.",
                    details={"child_journal_ids": [d.get("journal_id") for d in child_active]},
                )

        if jdata.get("status") != "finalizing":
            jdata["status"] = "finalizing"
            jdata["finalization_started_at"] = _iso_utc(time.time())
            _touch_journal(jdata)
            _write_json_atomic(jpath, jdata)
        in_flight = int(jdata.get("in_flight_mutations") or 0)

    # Step 2: Drain any already-in-flight mutations (new ones are already rejected).
    deadline = time.monotonic() + max(0.0, float(drain_timeout_s))
    while in_flight > 0 and time.monotonic() < deadline:
        time.sleep(0.01)
        with _mutex(mutex_path):
            cur = _read_json_nofollow(jpath)
            if cur is None:
                return {"ok": True, "device": key, "finalized": True, "reason": "removed"}
            in_flight = int(cur.get("in_flight_mutations") or 0)

    if in_flight > 0:
        _mark_wait_restore(
            mutex_path, jpath, f"{in_flight} in-flight mutation(s) did not drain before timeout"
        )
        raise OwnerHandoff(
            WAIT_RESTORE,
            device=key,
            explanation=f"{in_flight} in-flight mutation(s) did not finish before finalization timeout.",
            details={"journal_id": jdata.get("journal_id"), "in_flight_mutations": in_flight},
        )

    # Step 3: Validate preconditions (safe inactivity, device identity, reboot detection).
    if is_safe_inactive is not None:
        try:
            inactive_ok = bool(is_safe_inactive())
        except Exception:
            inactive_ok = False
        if not inactive_ok:
            _mark_wait_restore(mutex_path, jpath, "device inactivity could not be confirmed")
            raise OwnerHandoff(
                WAIT_RESTORE,
                device=key,
                explanation="Safe device inactivity could not be confirmed before restoring session state.",
                details={"journal_id": jdata.get("journal_id")},
            )

    with _mutex(mutex_path):
        jdata = _read_json_nofollow(jpath)
        if jdata is None:
            return {"ok": True, "device": key, "finalized": True, "reason": "removed"}
        mutations: list[dict[str, Any]] = list(jdata.get("mutations") or [])
        owned_procs: list[dict[str, Any]] = list(jdata.get("owned_processes") or [])
        owned_files: list[dict[str, Any]] = list(jdata.get("owned_files") or [])
        expected_hw = str((jdata.get("device_identity") or {}).get("hardware_id") or "")
        recorded_boot = str(jdata.get("boot_id") or "")
        state_checks: list[tuple[dict[str, Any], StateCheck]] = []
        state_checks_malformed = False
        try:
            state_checks = _load_state_checks(jdata)
        except ValueError:
            state_checks_malformed = True

    needs_device = (
        any(m.get("state") not in _TERMINAL_MUTATION_STATES for m in mutations)
        or any(not p.get("stopped") and p.get("kind") == "device" for p in owned_procs)
        or any(not f.get("removed") and f.get("scope") == "device" for f in owned_files)
        or any(check.required or adb is not None for _entry, check in state_checks)
    )

    current_boot_id = ""
    rebooted = False
    if needs_device:
        if adb is None:
            _mark_wait_restore(mutex_path, jpath, "device handle unavailable for recovery")
            raise OwnerHandoff(
                WAIT_RESTORE,
                device=key,
                explanation="Device is not connected; retained journal cannot be safely restored yet.",
                details={"journal_id": jdata.get("journal_id"), "recovery_mode": recovery_mode},
            )
        # Bounded at-most-1 confirmation attempt when checking device identity/reachability.
        ident_holder: list[dict[str, Any]] = []

        def _probe_identity() -> bool:
            if identity_probe is not None:
                info = dict(identity_probe(adb) or {})
            else:
                info = read_device_identity(adb, device_key=key)
            hw = str(info.get("hardware_id") or "")
            if require_confirmed_identity and expected_hw and hw != expected_hw:
                return False
            if require_confirmed_identity and not hw and (expected_hw or recovery_mode):
                return False
            ident_holder.clear()
            ident_holder.append(info)
            return True

        try:
            confirm_once_or_handoff(
                _probe_identity,
                code=WAIT_RESTORE,
                device=key,
                explanation="Device identity could not be confirmed for safe journal restoration.",
                details={"journal_id": jdata.get("journal_id"), "recovery_mode": recovery_mode},
                max_attempts=confirmation_attempts,
            )
        except OwnerHandoff as exc:
            _mark_wait_restore(mutex_path, jpath, exc.explanation)
            raise

        cur_ident = ident_holder[0] if ident_holder else {}
        current_boot_id = str(cur_ident.get("boot_id") or "")
        rebooted = bool(recorded_boot and current_boot_id and current_boot_id != recorded_boot)

    uncertain_items: list[str] = []
    restored_count = 0
    owner_edits_preserved = 0
    already_original_count = 0
    reboot_invalidated_count = 0

    # Step 4: Stop verified session-owned processes (invalidated automatically if rebooted).
    for proc_entry in owned_procs:
        if proc_entry.get("stopped"):
            continue
        ok, note = _stop_owned_process(
            proc_entry, adb, current_boot_id=current_boot_id, process_stopper=process_stopper
        )
        proc_entry["restore_note"] = note
        if ok:
            proc_entry["stopped"] = True
            if note == "invalidated_by_reboot":
                reboot_invalidated_count += 1
        else:
            uncertain_items.append(f"process:{proc_entry.get('pid')}:{note}")

    # Step 5: Restore settings in reverse order with unchanged-value & owner-edit protection
    # in BOTH normal teardown and crash recovery.
    for mut in reversed(mutations):
        state = str(mut.get("state") or "")
        if state in _TERMINAL_MUTATION_STATES:
            continue
        kind = str(mut.get("kind") or "")
        spec = MUTATION_SPECS.get(kind)
        if spec is None:
            mut["state"] = "uncertain"
            mut["restore_note"] = "unknown_mutation_kind"
            uncertain_items.append(f"mutation:{mut.get('seq')}:unknown_kind")
            continue

        persistent = bool(mut.get("persistent_across_reboot", spec.persistent_across_reboot))
        if rebooted and not persistent:
            mut["state"] = "skipped_transient_reboot"
            mut["restore_note"] = "invalidated_by_reboot"
            reboot_invalidated_count += 1
            continue

        orig_val = mut.get("original_value")
        intended_val = mut.get("intended_value")
        applied_val = mut.get("applied_value") if state == "applied" else intended_val

        if orig_val is None or str(orig_val).strip() == "":
            mut["state"] = "uncertain"
            mut["restore_note"] = "missing_original_value"
            uncertain_items.append(f"mutation:{mut.get('seq')}:missing_original")
            continue

        orig_s = str(orig_val).strip()
        expected_applied_s = str(applied_val).strip() if applied_val is not None else ""

        live = reader(adb, spec)
        if live is None or not str(live).strip():
            mut["state"] = "uncertain"
            mut["restore_note"] = "live_value_unreadable"
            uncertain_items.append(f"mutation:{mut.get('seq')}:{kind}:unreadable")
            continue
        live_s = str(live).strip()

        if live_s == orig_s:
            mut["state"] = "skipped_already_original"
            mut["restore_note"] = "already_original"
            already_original_count += 1
            continue

        if state == "pending":
            # Interrupted between device mutation and completion record.
            if expected_applied_s and live_s == expected_applied_s:
                try:
                    writer(adb, spec, orig_s)
                    mut["state"] = "restored"
                    mut["restore_note"] = (
                        "restored_pending_after_reboot" if rebooted else "restored_pending"
                    )
                    restored_count += 1
                except Exception as exc:
                    mut["state"] = "uncertain"
                    mut["restore_note"] = f"restore_failed:{redact_text(str(exc))[:120]}"
                    uncertain_items.append(f"mutation:{mut.get('seq')}:{kind}:restore_failed")
            else:
                # Neither original nor intended: genuinely uncertain! Do NOT overwrite.
                mut["state"] = "uncertain"
                mut["restore_note"] = "pending_value_mismatch"
                uncertain_items.append(f"mutation:{mut.get('seq')}:{kind}:pending_mismatch")
            continue

        # Applied mutation: protect owner edits identically in normal teardown & crash recovery.
        if expected_applied_s and live_s != expected_applied_s:
            mut["state"] = "skipped_owner_edit"
            mut["restore_note"] = "owner_edit_preserved"
            owner_edits_preserved += 1
            continue

        try:
            writer(adb, spec, orig_s)
            mut["state"] = "restored"
            mut["restore_note"] = "restored_after_reboot" if rebooted else "restored"
            restored_count += 1
        except Exception as exc:
            mut["state"] = "uncertain"
            mut["restore_note"] = f"restore_failed:{redact_text(str(exc))[:120]}"
            uncertain_items.append(f"mutation:{mut.get('seq')}:{kind}:restore_failed")

    # Step 6: Remove ONLY recorded run-owned files.
    files_removed = 0
    for fentry in owned_files:
        if fentry.get("removed"):
            continue
        ok, note = _remove_owned_file(fentry, adb, file_remover=file_remover)
        fentry["restore_note"] = note
        if ok:
            fentry["removed"] = True
            if note == "removed":
                files_removed += 1
        else:
            uncertain_items.append(f"file:{fentry.get('path')}:{note}")

    # Observe state checks only after every restore above has finished.
    if state_checks_malformed:
        uncertain_items.append("state_checks:malformed")
    state_results = _evaluate_state_checks(adb, state_checks)
    for (entry, _check), result in zip(state_checks, state_results):
        entry["status"] = result.status

    # Step 7: Persist finalized removal OR retain with WAIT_RESTORE (exit 20).
    with _mutex(mutex_path):
        jdata = _read_json_nofollow(jpath)
        if jdata is None:
            return {"ok": True, "device": key, "finalized": True, "reason": "removed"}
        jdata["mutations"] = mutations
        jdata["owned_processes"] = owned_procs
        jdata["owned_files"] = owned_files
        if state_checks:
            jdata["state_checks"] = [entry for entry, _check in state_checks]
        _touch_journal(jdata)
        if uncertain_items:
            reason_msg = f"incomplete recovery: {', '.join(uncertain_items[:5])}"
            jdata["status"] = "wait_restore"
            jdata["wait_restore_reason"] = redact_text(reason_msg)
            _write_json_atomic(jpath, jdata)
            raise OwnerHandoff(
                WAIT_RESTORE,
                device=key,
                explanation=redact_text(reason_msg),
                details={
                    "journal_id": jdata.get("journal_id"),
                    "uncertain_items": uncertain_items[:10],
                    "rebooted": rebooted,
                    "restored_count": restored_count,
                    "owner_edits_preserved": owner_edits_preserved,
                },
            )
        state_handoff = _state_check_handoff(key, jdata, state_results)
        if state_handoff is not None:
            jdata["status"] = "wait_restore"
            jdata["wait_restore_reason"] = state_handoff.explanation
            _write_json_atomic(jpath, jdata)
            raise state_handoff
        jdata["status"] = "finalized"
        jdata["wait_restore_reason"] = None
        summary = {
            "ok": True,
            "device": key,
            "journal_id": jdata.get("journal_id"),
            "mode": jdata.get("mode"),
            "finalized": True,
            "rebooted": rebooted,
            "restored_count": restored_count,
            "owner_edits_preserved": owner_edits_preserved,
            "already_original_count": already_original_count,
            "reboot_invalidated_count": reboot_invalidated_count,
            "files_removed": files_removed,
        }
        if state_results:
            summary["state_checks"] = [r.to_record() for r in state_results]
        if jdata.get("workflow_verdict") in VALID_WORKFLOW_VERDICTS:
            summary["workflow_verdict"] = jdata["workflow_verdict"]
        _assert_not_symlink(jpath)
        jpath.unlink(missing_ok=True)
        return summary


def _mark_wait_restore(mutex_path: Path, jpath: Path, reason: str) -> None:
    from .lock import _mutex, _read_json_nofollow, _write_json_atomic

    with _mutex(mutex_path):
        jdata = _read_json_nofollow(jpath)
        if jdata is None:
            return
        jdata["status"] = "wait_restore"
        jdata["wait_restore_reason"] = redact_text(reason)
        _touch_journal(jdata)
        _write_json_atomic(jpath, jdata)


def recover_device_journals(
    device: str,
    *,
    lock_dir: str | Path | None = None,
    adb: Any = None,
    role: str | None = None,
    pool_config: Any = None,
    local_host: str | None = None,
    value_reader: Callable[[Any, MutationSpec], str | None] | None = None,
    value_writer: Callable[[Any, MutationSpec, str], None] | None = None,
    process_stopper: Callable[[dict[str, Any], Any], bool] | None = None,
    file_remover: Callable[[dict[str, Any], Any], bool] | None = None,
    identity_probe: Callable[[Any], Mapping[str, Any]] | None = None,
    is_safe_inactive: Callable[[], bool] | None = None,
    drain_timeout_s: float = DEFAULT_DRAIN_TIMEOUT_S,
) -> list[dict[str, Any]]:
    """Recover all unresolved journals on `device` (children LIFO, then outer) fail-closed.

    Refuses unknown roles, preserves owner edits, validates identity & exclusivity,
    and retains any uncertain journal with `OwnerHandoff(WAIT_RESTORE)` (exit 20).
    """
    from .lock import _sanitize_key, resolve_lock_dir

    key = _sanitize_key(device)
    if role is not None:
        if role not in VALID_DEVICE_ROLES:
            from .lock import LockError

            raise LockError(f"unknown device role {role!r}; failing closed", reason="unknown_role", exit_code=3)
    else:
        resolve_device_role(device_key=key, pool_config=pool_config)

    resolved = resolve_lock_dir(lock_dir)
    if not resolved.exists():
        return []
    items = list_journal_paths(resolved, key)
    if not items:
        return []

    results: list[dict[str, Any]] = []
    for _jpath, jdata in items:
        jid = str(jdata.get("journal_id") or "")
        res = finalize_journal(
            key,
            lock_dir=resolved,
            journal_id=jid or None,
            adb=adb,
            recovery_mode=True,
            drain_timeout_s=drain_timeout_s,
            require_confirmed_identity=True,
            value_reader=value_reader,
            value_writer=value_writer,
            process_stopper=process_stopper,
            file_remover=file_remover,
            identity_probe=identity_probe,
            is_safe_inactive=is_safe_inactive,
            local_host=local_host,
        )
        results.append(res)
    return results


def restore_mutation_entries(
    device: str,
    op_ids: Sequence[str],
    *,
    journal_id: str | None = None,
    lock_dir: str | Path | None = None,
    adb: Any = None,
    value_reader: Callable[[Any, MutationSpec], str | None] | None = None,
    value_writer: Callable[[Any, MutationSpec, str], None] | None = None,
) -> dict[str, Any]:
    """Restore a specific subset of mutation `op_ids` within an open journal (e.g. `BrightnessGuard`).

    Applies the exact same unchanged-value and owner-edit protection as teardown/recovery.
    """
    from .lock import (
        _ensure_lock_dir,
        _mutex,
        _paths_for,
        _read_json_nofollow,
        _sanitize_key,
        _write_json_atomic,
        resolve_lock_dir,
    )

    if not op_ids:
        return {"ok": True, "restored": 0, "owner_edits_preserved": 0, "already_original": 0}
    target_ids = set(op_ids)
    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    _meta_path, mutex_path, _exec_path, _q_path = _paths_for(resolved, key)
    reader = value_reader or _read_setting_value
    writer = value_writer or _write_setting_value

    restored = 0
    owner_edits = 0
    already_orig = 0
    uncertain: list[str] = []

    with _mutex(mutex_path):
        jpath = _find_journal_path_by_id(resolved, key, journal_id)
        if jpath is None:
            return {"ok": True, "restored": 0, "owner_edits_preserved": 0, "already_original": 0}
        jdata = _read_json_nofollow(jpath)
        if jdata is None:
            return {"ok": True, "restored": 0, "owner_edits_preserved": 0, "already_original": 0}
        mutations: list[dict[str, Any]] = list(jdata.get("mutations") or [])
        for mut in reversed(mutations):
            if mut.get("op_id") not in target_ids:
                continue
            if mut.get("state") in _TERMINAL_MUTATION_STATES:
                continue
            spec = MUTATION_SPECS.get(str(mut.get("kind") or ""))
            if spec is None or adb is None:
                mut["state"] = "uncertain"
                mut["restore_note"] = "restore_unavailable"
                uncertain.append(str(mut.get("op_id")))
                continue
            orig_s = str(mut.get("original_value") or "").strip()
            expected_s = str(
                (mut.get("applied_value") if mut.get("state") == "applied" else mut.get("intended_value"))
                or ""
            ).strip()
            live = reader(adb, spec)
            if live is None or not str(live).strip():
                mut["state"] = "uncertain"
                mut["restore_note"] = "live_value_unreadable"
                uncertain.append(str(mut.get("op_id")))
                continue
            live_s = str(live).strip()
            if live_s == orig_s:
                mut["state"] = "skipped_already_original"
                mut["restore_note"] = "already_original"
                already_orig += 1
                continue
            if mut.get("state") == "applied" and expected_s and live_s != expected_s:
                mut["state"] = "skipped_owner_edit"
                mut["restore_note"] = "owner_edit_preserved"
                owner_edits += 1
                continue
            if mut.get("state") == "pending" and (not expected_s or live_s != expected_s):
                mut["state"] = "uncertain"
                mut["restore_note"] = "pending_value_mismatch"
                uncertain.append(str(mut.get("op_id")))
                continue
            try:
                writer(adb, spec, orig_s)
                mut["state"] = "restored"
                mut["restore_note"] = "restored"
                restored += 1
            except Exception as exc:
                mut["state"] = "uncertain"
                mut["restore_note"] = f"restore_failed:{redact_text(str(exc))[:120]}"
                uncertain.append(str(mut.get("op_id")))
        jdata["mutations"] = mutations
        _touch_journal(jdata)
        if uncertain:
            jdata["status"] = "wait_restore"
            jdata["wait_restore_reason"] = f"partial restore failed: {', '.join(uncertain)}"
        _write_json_atomic(jpath, jdata)
    if uncertain:
        raise OwnerHandoff(
            WAIT_RESTORE,
            device=key,
            explanation=f"Could not safely restore mutation(s): {', '.join(uncertain)}",
            details={"journal_id": journal_id, "uncertain_op_ids": uncertain},
        )
    return {
        "ok": True,
        "restored": restored,
        "owner_edits_preserved": owner_edits,
        "already_original": already_orig,
    }
