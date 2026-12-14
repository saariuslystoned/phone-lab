"""Cooperative filesystem device locks, quarantine checks, and busy-process guards."""
from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import secrets
import socket
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from .adb import device_tag, redact_text

LOCK_EXIT_CODE = 4
LOCK_SCHEMA = "smoky.device-lock.v1"
ACCEPTED_SCHEMAS = ("smoky.device-lock.v1", "phone-lab.device-lock.v1")
DEFAULT_TTL_S = 1800.0
DEFAULT_BUSY_PROCESSES = ("llama-bench", "llama-server", "dolphin", "winlator", "egggame")

_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class LockError(Exception):
    """Device is locked, quarantined, busy, or lock metadata is unsafe. Maps to CLI exit 4."""

    exit_code = LOCK_EXIT_CODE

    def __init__(self, message: str, *, reason: str = "locked") -> None:
        super().__init__(redact_text(message))
        self.reason = reason


def _sanitize_key(raw: str) -> str:
    cleaned = _KEY_RE.sub("-", raw.strip()).strip(".-")
    if not cleaned or cleaned in (".", ".."):
        return "unknown"
    return cleaned


def device_lock_key(adb: Any) -> str:
    """Return the safe cooperative lock key for `adb` (codename-first, never raw serial)."""
    if isinstance(adb, str):
        return _sanitize_key(adb)
    lock_key = getattr(adb, "lock_key", None)
    if isinstance(lock_key, str) and lock_key and lock_key != "unknown":
        return _sanitize_key(lock_key)
    codename = getattr(adb, "device_codename", None)
    if isinstance(codename, str) and codename.strip():
        return _sanitize_key(device_tag(codename))
    tag = getattr(adb, "tag", None)
    if isinstance(tag, str) and tag and tag != "unknown":
        return _sanitize_key(tag)
    model = getattr(adb, "model", None) or "unknown"
    hw_id = getattr(adb, "hardware_id", None)
    derived = device_tag(str(model), disambiguator=str(hw_id) if hw_id else None)
    if derived == "unknown" and hw_id:
        return _sanitize_key(str(hw_id))
    return _sanitize_key(derived)


def resolve_lock_dir(lock_dir: str | Path | None = None) -> Path:
    """Resolve lock dir: explicit > PHONELAB_LOCK_DIR > SMOKY_DEVICE_LOCK_DIR > ~/.local/state/smoky/device-locks."""
    raw = (
        str(lock_dir)
        if lock_dir is not None and str(lock_dir).strip()
        else os.environ.get("PHONELAB_LOCK_DIR")
        or os.environ.get("SMOKY_DEVICE_LOCK_DIR")
        or str(Path.home() / ".local" / "state" / "smoky" / "device-locks")
    )
    path = Path(raw).expanduser()
    if path.is_symlink():
        raise LockError(f"lock directory must not be a symlink: {path}", reason="symlink")
    return path


def _ensure_lock_dir(lock_dir: Path) -> Path:
    if lock_dir.is_symlink():
        raise LockError(f"lock directory must not be a symlink: {lock_dir}", reason="symlink")
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if lock_dir.is_symlink():
        raise LockError(f"lock directory must not be a symlink: {lock_dir}", reason="symlink")
    os.chmod(lock_dir, 0o700)
    return lock_dir


def _assert_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise LockError(f"lock file must not be a symlink: {path.name}", reason="symlink")


def _paths_for(lock_dir: Path, device: str) -> tuple[Path, Path, Path, Path]:
    key = _sanitize_key(device)
    return (
        lock_dir / f"{key}.json",
        lock_dir / f".{key}.lock",
        lock_dir / f".{key}.exec.lock",
        lock_dir / f"quarantine-{key}.json",
    )


def _open_nofollow_rw(path: Path) -> int:
    _assert_not_symlink(path)
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | _NOFOLLOW, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise LockError(f"lock file must not be a symlink: {path.name}", reason="symlink") from None
        raise
    os.fchmod(fd, 0o600)
    return fd


def _read_json_nofollow(path: Path) -> dict[str, Any] | None:
    _assert_not_symlink(path)
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise LockError(f"lock file must not be a symlink: {path.name}", reason="symlink") from None
        raise
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except ValueError as exc:
        raise LockError(f"corrupt lock metadata in {path.name}: {exc}", reason="corrupt") from None
    if not isinstance(data, dict):
        raise LockError(f"invalid lock metadata in {path.name}: expected JSON object", reason="corrupt")
    return data


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    _assert_not_symlink(path)
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}.{time.time_ns()}"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise LockError("refusing symlink while writing lock file", reason="symlink") from None
        raise
    try:
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            Path(tmp_path).unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def _expiry_epoch(data: dict[str, Any]) -> float | None:
    for key in ("expires_at_epoch", "expires_at", "until_epoch", "until"):
        parsed = _parse_epoch(data.get(key))
        if parsed is not None:
            return parsed
    acquired = _parse_epoch(data.get("acquired_at_epoch")) or _parse_epoch(data.get("acquired_at"))
    ttl = data.get("ttl_s")
    if ttl is None and isinstance(data.get("ttl_minutes"), (int, float)):
        ttl = float(data["ttl_minutes"]) * 60.0
    if acquired is not None and isinstance(ttl, (int, float)):
        return acquired + float(ttl)
    return None


def _validate_lock_payload(data: dict[str, Any], path: Path) -> None:
    schema = data.get("schema")
    if schema is not None and schema not in ACCEPTED_SCHEMAS:
        raise LockError(f"unsupported lock schema {schema!r} in {path.name}", reason="corrupt")


def _is_live_lock(data: dict[str, Any] | None, *, now: float) -> bool:
    if not data:
        return False
    exp = _expiry_epoch(data)
    if exp is None:
        return True
    return exp > now


def _is_active_quarantine(data: dict[str, Any] | None, *, now: float) -> bool:
    if not data:
        return False
    exp = _expiry_epoch(data)
    if exp is None:
        return True
    return exp > now


@contextmanager
def _mutex(mutex_path: Path) -> Iterator[None]:
    fd = _open_nofollow_rw(mutex_path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _build_lock_payload(
    device: str,
    owner: str,
    ttl_s: float,
    *,
    now: float,
    command: str = "",
    acquired_at: str | None = None,
    acquired_at_epoch: float | None = None,
    lease_id: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    acq_epoch = acquired_at_epoch if acquired_at_epoch is not None else now
    acq_iso = acquired_at or _iso_utc(acq_epoch)
    exp_epoch = now + float(ttl_s)
    minutes_raw = float(ttl_s) / 60.0
    ttl_minutes: int | float = (
        int(minutes_raw) if minutes_raw.is_integer() and minutes_raw >= 1 else max(round(minutes_raw, 3), 0.001)
    )
    return {
        "schema": LOCK_SCHEMA,
        "device": device,
        "owner": owner,
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "command": command,
        "lease_id": lease_id or secrets.token_hex(8),
        "note": note,
        "iface": None,
        "adb_serial": None,
        "acquired_at": acq_iso,
        "acquired_at_epoch": acq_epoch,
        "renewed_at": _iso_utc(now),
        "expires_at": _iso_utc(exp_epoch),
        "expires_at_epoch": exp_epoch,
        "ttl_s": float(ttl_s),
        "ttl_minutes": ttl_minutes,
    }


_SERIAL_KEYS = frozenset(
    {
        "adb_serial",
        "serial",
        "device_serial",
        "usb_serial",
        "wireless_serial",
        "alternate_serials",
        "serials",
    }
)


def _extract_serials(value: Any, found: list[str]) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            if str(k).lower() in _SERIAL_KEYS:
                if isinstance(v, str) and v:
                    found.append(v)
                elif isinstance(v, list):
                    for item in v:
                        if isinstance(item, str) and item:
                            found.append(item)
            else:
                _extract_serials(v, found)
    elif isinstance(value, list):
        for item in value:
            _extract_serials(item, found)


def _scrub_value(value: Any, secrets: Sequence[str], *, key: str | None = None) -> Any:
    if key is not None and key.lower() in _SERIAL_KEYS:
        if isinstance(value, list):
            return ["<serial>" for _ in value]
        return "<serial>" if value else value
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, list):
        return [_scrub_value(v, secrets) for v in value]
    if isinstance(value, dict):
        return {k: _scrub_value(v, secrets, key=str(k)) for k, v in value.items()}
    return value


def _sanitize_lock_record(data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Scrub serial-bearing fields (`adb_serial`, `serial`, etc.) and inline endpoints from lock metadata."""
    if data is None:
        return None
    secrets: list[str] = []
    _extract_serials(data, secrets)
    return _scrub_value(data, tuple(secrets))


def lock_status(device: str, *, lock_dir: str | Path | None = None) -> dict[str, Any]:
    """Inspect current lock and quarantine state for `device` without mutating it."""
    key = _sanitize_key(device)
    resolved = resolve_lock_dir(lock_dir)
    meta_path, _mutex_path, _exec_path, quarantine_path = _paths_for(resolved, key)
    now = time.time()

    quarantine = _read_json_nofollow(quarantine_path) if resolved.exists() else None
    quarantined = _is_active_quarantine(quarantine, now=now)

    lock_data = _read_json_nofollow(meta_path) if resolved.exists() else None
    if lock_data is not None:
        _validate_lock_payload(lock_data, meta_path)
    live = _is_live_lock(lock_data, now=now)
    expired = bool(lock_data is not None and not live)

    return {
        "device": key,
        "lock_dir": str(resolved),
        "locked": live,
        "expired": expired,
        "quarantined": quarantined,
        "lock": _sanitize_lock_record(lock_data),
        "quarantine": _sanitize_lock_record(quarantine),
    }


def acquire_lock(
    device: str,
    *,
    owner: str,
    ttl_s: float = DEFAULT_TTL_S,
    lock_dir: str | Path | None = None,
    command: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Acquire (or re-acquire for the same owner) the cooperative lock for `device`."""
    if not owner or not owner.strip():
        raise LockError("lock owner must be non-empty", reason="invalid_owner")
    if ttl_s <= 0:
        raise LockError("lock ttl_s must be positive", reason="invalid_ttl")

    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    meta_path, mutex_path, _exec_path, quarantine_path = _paths_for(resolved, key)

    with _mutex(mutex_path):
        now = time.time()
        quarantine = _read_json_nofollow(quarantine_path)
        if _is_active_quarantine(quarantine, now=now):
            reason = (quarantine or {}).get("reason") or "quarantined"
            raise LockError(f"device {key} is quarantined: {reason}", reason="quarantined")

        existing = _read_json_nofollow(meta_path)
        if existing is not None:
            _validate_lock_payload(existing, meta_path)
            if _is_live_lock(existing, now=now):
                if existing.get("owner") != owner and not force:
                    raise LockError(
                        f"device {key} is locked by {existing.get('owner')!r} until {existing.get('expires_at')}",
                        reason="locked",
                    )
                if existing.get("owner") == owner:
                    payload = _build_lock_payload(
                        key,
                        owner,
                        ttl_s,
                        now=now,
                        command=command or str(existing.get("command", "")),
                        acquired_at=existing.get("acquired_at"),
                        acquired_at_epoch=_parse_epoch(existing.get("acquired_at_epoch"))
                        or _parse_epoch(existing.get("acquired_at")),
                        lease_id=existing.get("lease_id"),
                        note=existing.get("note"),
                    )
                    _write_json_atomic(meta_path, payload)
                    return payload

        payload = _build_lock_payload(key, owner, ttl_s, now=now, command=command)
        _write_json_atomic(meta_path, payload)
        return payload


def renew_lock(
    device: str,
    *,
    owner: str | None = None,
    ttl_s: float = DEFAULT_TTL_S,
    lock_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Extend the lease on a live lock for `device`."""
    if ttl_s <= 0:
        raise LockError("lock ttl_s must be positive", reason="invalid_ttl")

    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    meta_path, mutex_path, _exec_path, quarantine_path = _paths_for(resolved, key)

    with _mutex(mutex_path):
        now = time.time()
        quarantine = _read_json_nofollow(quarantine_path)
        if _is_active_quarantine(quarantine, now=now):
            reason = (quarantine or {}).get("reason") or "quarantined"
            raise LockError(f"device {key} is quarantined: {reason}", reason="quarantined")

        existing = _read_json_nofollow(meta_path)
        if existing is None:
            raise LockError(f"device {key} is not locked", reason="not_locked")
        _validate_lock_payload(existing, meta_path)
        if not _is_live_lock(existing, now=now):
            raise LockError(f"device {key} lock has expired", reason="expired")
        if owner is not None and existing.get("owner") != owner:
            raise LockError(
                f"device {key} is locked by {existing.get('owner')!r}, not {owner!r}",
                reason="owner_mismatch",
            )
        eff_owner = owner if owner is not None else str(existing.get("owner") or "")
        payload = _build_lock_payload(
            key,
            eff_owner,
            ttl_s,
            now=now,
            command=str(existing.get("command", "")),
            acquired_at=existing.get("acquired_at"),
            acquired_at_epoch=_parse_epoch(existing.get("acquired_at_epoch"))
            or _parse_epoch(existing.get("acquired_at")),
            lease_id=existing.get("lease_id"),
            note=existing.get("note"),
        )
        _write_json_atomic(meta_path, payload)
        return payload


def release_lock(
    device: str,
    *,
    owner: str | None = None,
    lock_dir: str | Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Release `device`'s lock file if present (enforcing owner match unless `force=True`)."""
    key = _sanitize_key(device)
    resolved = resolve_lock_dir(lock_dir)
    meta_path, mutex_path, _exec_path, _quarantine_path = _paths_for(resolved, key)
    if not resolved.exists():
        return {"released": False, "device": key, "reason": "not_locked"}

    _ensure_lock_dir(resolved)
    with _mutex(mutex_path):
        now = time.time()
        existing = _read_json_nofollow(meta_path)
        if existing is None:
            return {"released": False, "device": key, "reason": "not_locked"}
        _validate_lock_payload(existing, meta_path)
        if (
            not force
            and owner is not None
            and _is_live_lock(existing, now=now)
            and existing.get("owner") != owner
        ):
            raise LockError(
                f"device {key} is locked by {existing.get('owner')!r}, not {owner!r}",
                reason="owner_mismatch",
            )
        _assert_not_symlink(meta_path)
        meta_path.unlink(missing_ok=True)
        return {"released": True, "device": key, "owner": existing.get("owner")}


def check_busy_processes(
    adb: Any,
    patterns: Sequence[str] = DEFAULT_BUSY_PROCESSES,
) -> list[str]:
    """Return any busy process patterns currently running on the device (`ps -A`)."""
    if not patterns:
        return []
    output = adb.shell("ps", "-A")
    if not output:
        return []
    matched: list[str] = []
    lowered_patterns = [(p, p.casefold()) for p in patterns if p]
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("USER ") or upper.startswith("PID "):
            continue
        cols = line.split()
        proc_name = cols[-1] if cols else line
        if proc_name in ("ps", "/system/bin/ps", "sh"):
            continue
        haystack = line.casefold()
        for pat, pat_low in lowered_patterns:
            if pat_low in haystack and pat not in matched:
                matched.append(pat)
    return matched


@contextmanager
def device_guard(
    adb: Any,
    *,
    owner: str | None = None,
    lock_dir: str | Path | None = None,
    ttl_s: float = DEFAULT_TTL_S,
    command: str = "",
    check_busy: bool = True,
    busy_patterns: Sequence[str] = DEFAULT_BUSY_PROCESSES,
    no_lock: bool = False,
) -> Iterator[dict[str, Any] | None]:
    """Cooperative execution guard for mutating device operations.

    - Refuses active quarantines and live locks held by other owners (`LockError`, exit 4).
    - Reuses a live lock already held by `owner` without releasing it on exit.
    - Otherwise acquires a lock for this guard and releases it on exit.
    - Holds `LOCK_SH` on `.<device>.exec.lock` for the duration of the guarded block.
    - Checks `check_busy_processes(adb, busy_patterns)` when `check_busy=True`.
    """
    if no_lock:
        yield None
        return

    key = device_lock_key(adb)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    meta_path, mutex_path, exec_path, quarantine_path = _paths_for(resolved, key)
    eff_owner = owner or f"phonelab-{os.getpid()}"
    acquired_by_guard = False
    lock_info: dict[str, Any]

    with _mutex(mutex_path):
        now = time.time()
        quarantine = _read_json_nofollow(quarantine_path)
        if _is_active_quarantine(quarantine, now=now):
            reason = (quarantine or {}).get("reason") or "quarantined"
            raise LockError(f"device {key} is quarantined: {reason}", reason="quarantined")

        existing = _read_json_nofollow(meta_path)
        if existing is not None:
            _validate_lock_payload(existing, meta_path)
            if _is_live_lock(existing, now=now):
                if owner is not None and existing.get("owner") == owner:
                    lock_info = _sanitize_lock_record(existing) or existing
                else:
                    raise LockError(
                        f"device {key} is locked by {existing.get('owner')!r} until {existing.get('expires_at')}",
                        reason="locked",
                    )
            else:
                lock_info = _build_lock_payload(key, eff_owner, ttl_s, now=now, command=command)
                _write_json_atomic(meta_path, lock_info)
                acquired_by_guard = True
        else:
            lock_info = _build_lock_payload(key, eff_owner, ttl_s, now=now, command=command)
            _write_json_atomic(meta_path, lock_info)
            acquired_by_guard = True

    exec_fd: int | None = None
    try:
        exec_fd = _open_nofollow_rw(exec_path)
        try:
            fcntl.flock(exec_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LockError(f"device {key} has an exclusive execution lock", reason="locked") from None

        if check_busy:
            busy = check_busy_processes(adb, patterns=busy_patterns)
            if busy:
                raise LockError(
                    f"device {key} is busy with running processes: {', '.join(busy)}",
                    reason="busy",
                )

        yield lock_info
    finally:
        if exec_fd is not None:
            try:
                fcntl.flock(exec_fd, fcntl.LOCK_UN)
            finally:
                os.close(exec_fd)
        if acquired_by_guard:
            try:
                release_lock(key, owner=eff_owner, lock_dir=resolved)
            except Exception:
                pass
