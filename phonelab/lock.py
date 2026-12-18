"""Cooperative filesystem device locks, heartbeat/expiry, quarantine, reconciliation, and busy-process guards."""
from __future__ import annotations

import errno
import fcntl
import inspect
import json
import os
import re
import secrets
import socket
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from .adb import AdbError, device_tag, redact_text

LOCK_EXIT_CODE = 4
LOCK_SCHEMA = "smoky.device-lock.v1"
QUARANTINE_SCHEMA = "smoky.device-quarantine.v1"
RECONCILE_SCHEMA = "smoky.device-reconcile.v1"
ACCEPTED_SCHEMAS = ("smoky.device-lock.v1", "phone-lab.device-lock.v1")
DEFAULT_TTL_S = 1800.0
_UI_PROCESSES = ("dolphin", "winlator", "egggame")
DEFAULT_BUSY_PROCESSES = ("llama-bench", "llama-server", *_UI_PROCESSES)
_UI_COMMANDS = {"tap", "double-tap", "drag", "swipe", "key", "dismiss-modals", "force-stop"}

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


def _reconcile_path_for(lock_dir: Path, device: str) -> Path:
    return lock_dir / f"reconciled-{_sanitize_key(device)}.json"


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
    if isinstance(value, (int, float)) and not isinstance(value, bool):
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
    base = (
        _parse_epoch(data.get("heartbeat_at_epoch"))
        or _parse_epoch(data.get("heartbeat_at"))
        or _parse_epoch(data.get("acquired_at_epoch"))
        or _parse_epoch(data.get("acquired_at"))
    )
    ttl = data.get("ttl_seconds")
    if ttl is None:
        ttl = data.get("ttl_s")
    if ttl is None and isinstance(data.get("ttl_minutes"), (int, float)):
        ttl = float(data["ttl_minutes"]) * 60.0
    if base is not None and isinstance(ttl, (int, float)):
        return base + float(ttl)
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
    if data.get("quarantined") is False:
        return False
    exp = _expiry_epoch(data)
    if exp is None:
        return True
    return exp > now


def _get_process_start_token(pid: int) -> str | None:
    """Return a fast host-local process incarnation token when `/proc/<pid>/stat` is available."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        raw = stat_path.read_text(encoding="utf-8")
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    fields = raw[rparen + 1 :].split()
    if len(fields) <= 19:
        return None
    return f"proc-starttime:{fields[19]}"


def _is_same_host_pid_alive(
    pid: int,
    expected_token: str | None = None,
    *,
    token_probe: Callable[[int], str | None] | None = None,
) -> bool:
    """Check whether `pid` is alive on this host and matches `expected_token` (when both are available)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        if exc.errno != errno.EPERM:
            return False

    if isinstance(expected_token, str) and expected_token:
        probe = token_probe or _get_process_start_token
        live_token = probe(pid)
        if live_token is not None and live_token != expected_token:
            return False
    return True


def _detect_stale_reason(
    data: dict[str, Any],
    *,
    now: float,
    current_host: str | None = None,
    token_probe: Callable[[int], str | None] | None = None,
) -> str | None:
    """Return `'expired_holder'` or `'dead_holder_pid'` when `data` is stale, else `None`."""
    if not _is_live_lock(data, now=now):
        return "expired_holder"
    holder_host = data.get("host")
    holder_pid = data.get("pid")
    eff_host = current_host if current_host is not None else socket.gethostname()
    if (
        isinstance(holder_host, str)
        and holder_host == eff_host
        and isinstance(holder_pid, int)
        and not isinstance(holder_pid, bool)
    ):
        expected_tok = data.get("process_start_token")
        tok_str = expected_tok if isinstance(expected_tok, str) and expected_tok else None
        if not _is_same_host_pid_alive(holder_pid, tok_str, token_probe=token_probe):
            return "dead_holder_pid"
    return None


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
    heartbeat_seq: int = 0,
    pid: int | None = None,
    host: str | None = None,
    process_start_token: str | None = None,
    workload: str | None = None,
    lease_id: str | None = None,
    note: str | None = None,
    token_probe: Callable[[int], str | None] | None = None,
) -> dict[str, Any]:
    acq_epoch = acquired_at_epoch if acquired_at_epoch is not None else now
    acq_iso = acquired_at or _iso_utc(acq_epoch)
    hb_iso = _iso_utc(now)
    eff_ttl = float(ttl_s)
    exp_epoch = now + eff_ttl
    eff_pid = int(pid) if pid is not None else os.getpid()
    eff_host = host if host is not None else socket.gethostname()
    eff_token = process_start_token
    if eff_token is None and eff_host == socket.gethostname():
        probe = token_probe or _get_process_start_token
        eff_token = probe(eff_pid)
    minutes_raw = eff_ttl / 60.0
    ttl_minutes: int | float = (
        int(minutes_raw) if minutes_raw.is_integer() and minutes_raw >= 1 else max(round(minutes_raw, 3), 0.001)
    )
    return {
        "schema": LOCK_SCHEMA,
        "device": device,
        "owner": owner,
        "pid": eff_pid,
        "host": eff_host,
        "process_start_token": eff_token,
        "workload": workload,
        "command": command,
        "lease_id": lease_id or secrets.token_hex(8),
        "note": note,
        "iface": None,
        "adb_serial": None,
        "acquired_at": acq_iso,
        "acquired_at_epoch": acq_epoch,
        "heartbeat_at": hb_iso,
        "heartbeat_at_epoch": now,
        "heartbeat_seq": int(heartbeat_seq),
        "renewed_at": hb_iso,
        "expires_at": _iso_utc(exp_epoch),
        "expires_at_epoch": exp_epoch,
        "ttl_seconds": eff_ttl,
        "ttl_s": eff_ttl,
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


def _scrub_value(value: Any, secrets_seq: Sequence[str], *, key: str | None = None) -> Any:
    if key is not None and key.lower() in _SERIAL_KEYS:
        if isinstance(value, list):
            return ["<serial>" for _ in value]
        return "<serial>" if value else value
    if isinstance(value, str):
        return redact_text(value, secrets_seq)
    if isinstance(value, list):
        return [_scrub_value(v, secrets_seq) for v in value]
    if isinstance(value, dict):
        return {k: _scrub_value(v, secrets_seq, key=str(k)) for k, v in value.items()}
    return value


def _sanitize_lock_record(data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Scrub serial-bearing fields (`adb_serial`, `serial`, etc.) and inline endpoints from lock metadata."""
    if data is None:
        return None
    found: list[str] = []
    _extract_serials(data, found)
    return _scrub_value(data, tuple(found))


def _persist_stale_quarantine(
    *,
    key: str,
    meta_path: Path,
    quarantine_path: Path,
    stale_reason: str,
    stale_holder: dict[str, Any],
    existing_quarantine: dict[str, Any] | None,
    now: float,
) -> dict[str, Any]:
    """Persist dirty-device quarantine state for an expired or dead-PID holder and clear stale lock file."""
    sanitized_holder = _sanitize_lock_record(stale_holder) or {}
    ext_reason = (
        (existing_quarantine.get("quarantine_reason") or existing_quarantine.get("reason"))
        if (_is_active_quarantine(existing_quarantine, now=now) and existing_quarantine is not None)
        else None
    )
    if existing_quarantine is not None and ext_reason and ext_reason not in ("expired_holder", "dead_holder_pid"):
        q_payload = dict(existing_quarantine)
        q_payload.setdefault("quarantined", True)
        q_payload.setdefault("quarantine_reason", str(ext_reason))
        q_payload.setdefault("stale_holder", sanitized_holder)
    else:
        q_payload = {
            "schema": QUARANTINE_SCHEMA,
            "device": key,
            "quarantined": True,
            "reason": stale_reason,
            "quarantine_reason": stale_reason,
            "quarantined_at": _iso_utc(now),
            "quarantined_at_epoch": now,
            "detected_by_host": socket.gethostname(),
            "detected_by_pid": os.getpid(),
            "stale_holder": sanitized_holder,
        }
    _write_json_atomic(quarantine_path, _sanitize_lock_record(q_payload) or q_payload)
    _assert_not_symlink(meta_path)
    meta_path.unlink(missing_ok=True)
    return q_payload


def _quarantine_error_message(key: str, quarantine: dict[str, Any] | None) -> str:
    q = quarantine or {}
    q_reason = q.get("quarantine_reason") or q.get("reason") or "quarantined"
    stale = q.get("stale_holder") if isinstance(q.get("stale_holder"), dict) else None
    holder_note = f" (stale owner={stale.get('owner')!r})" if stale and stale.get("owner") else ""
    return (
        f"device {key} is quarantined ({q_reason}){holder_note}; "
        "run `phonelab lock reconcile` after verifying host and device state"
    )


def lock_status(
    device: str,
    *,
    lock_dir: str | Path | None = None,
    token_probe: Callable[[int], str | None] | None = None,
) -> dict[str, Any]:
    """Inspect lock state for `device`, transitioning stale/dead-PID holders into dirty-device quarantine."""
    key = _sanitize_key(device)
    resolved = resolve_lock_dir(lock_dir)
    meta_path, mutex_path, _exec_path, quarantine_path = _paths_for(resolved, key)
    reconcile_path = _reconcile_path_for(resolved, key)

    if not resolved.exists():
        return {
            "device": key,
            "lock_dir": str(resolved),
            "locked": False,
            "expired": False,
            "quarantined": False,
            "quarantine_reason": None,
            "stale_holder": None,
            "lock": None,
            "quarantine": None,
            "last_reconciliation": None,
        }

    _ensure_lock_dir(resolved)
    with _mutex(mutex_path):
        now = time.time()
        quarantine = _read_json_nofollow(quarantine_path)
        lock_data = _read_json_nofollow(meta_path)
        if lock_data is not None:
            _validate_lock_payload(lock_data, meta_path)
            stale_reason = _detect_stale_reason(lock_data, now=now, token_probe=token_probe)
            if stale_reason is not None:
                quarantine = _persist_stale_quarantine(
                    key=key,
                    meta_path=meta_path,
                    quarantine_path=quarantine_path,
                    stale_reason=stale_reason,
                    stale_holder=lock_data,
                    existing_quarantine=quarantine,
                    now=now,
                )
                lock_data = None

        quarantined = _is_active_quarantine(quarantine, now=now)
        sanitized_lock = _sanitize_lock_record(lock_data)
        sanitized_quarantine = _sanitize_lock_record(quarantine)
        q_reason: str | None = None
        stale_holder: dict[str, Any] | None = None
        if quarantined and sanitized_quarantine is not None:
            raw_reason = sanitized_quarantine.get("quarantine_reason") or sanitized_quarantine.get("reason")
            q_reason = str(raw_reason) if raw_reason else "quarantined"
            if isinstance(sanitized_quarantine.get("stale_holder"), dict):
                stale_holder = sanitized_quarantine["stale_holder"]

        live = bool(lock_data is not None and _is_live_lock(lock_data, now=now))
        expired = bool(q_reason == "expired_holder")
        last_reconcile = _read_json_nofollow(reconcile_path)

        return {
            "device": key,
            "lock_dir": str(resolved),
            "locked": live,
            "expired": expired,
            "quarantined": quarantined,
            "quarantine_reason": q_reason,
            "stale_holder": stale_holder,
            "lock": sanitized_lock,
            "quarantine": sanitized_quarantine,
            "last_reconciliation": _sanitize_lock_record(last_reconcile),
        }


def acquire_lock(
    device: str,
    *,
    owner: str,
    ttl_s: float = DEFAULT_TTL_S,
    ttl_seconds: float | None = None,
    lock_dir: str | Path | None = None,
    command: str = "",
    force: bool = False,
    pid: int | None = None,
    default_pid: int | None = None,
    host: str | None = None,
    process_start_token: str | None = None,
    workload: str | None = None,
    token_probe: Callable[[int], str | None] | None = None,
) -> dict[str, Any]:
    """Acquire or refresh a lease. `default_pid` applies only to new leases, not a refresh of a tracked holder."""
    if not owner or not owner.strip():
        raise LockError("lock owner must be non-empty", reason="invalid_owner")
    eff_ttl = float(ttl_seconds) if ttl_seconds is not None else float(ttl_s)
    if eff_ttl <= 0:
        raise LockError("lock ttl_s must be positive", reason="invalid_ttl")

    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    meta_path, mutex_path, _exec_path, quarantine_path = _paths_for(resolved, key)

    with _mutex(mutex_path):
        now = time.time()
        quarantine = _read_json_nofollow(quarantine_path)
        existing = _read_json_nofollow(meta_path)
        if existing is not None:
            _validate_lock_payload(existing, meta_path)
            stale_reason = _detect_stale_reason(existing, now=now, token_probe=token_probe)
            if stale_reason is not None:
                quarantine = _persist_stale_quarantine(
                    key=key,
                    meta_path=meta_path,
                    quarantine_path=quarantine_path,
                    stale_reason=stale_reason,
                    stale_holder=existing,
                    existing_quarantine=quarantine,
                    now=now,
                )
                raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")

        if _is_active_quarantine(quarantine, now=now):
            raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")

        if existing is not None:
            if existing.get("owner") != owner and not force:
                raise LockError(
                    f"device {key} is locked by {existing.get('owner')!r} until {existing.get('expires_at')}",
                    reason="locked",
                )
            if existing.get("owner") == owner:
                prev_seq = existing.get("heartbeat_seq")
                next_seq = (int(prev_seq) + 1) if isinstance(prev_seq, int) and not isinstance(prev_seq, bool) else 1
                payload = _build_lock_payload(
                    key,
                    owner,
                    eff_ttl,
                    now=now,
                    command=command or str(existing.get("command", "")),
                    acquired_at=existing.get("acquired_at"),
                    acquired_at_epoch=_parse_epoch(existing.get("acquired_at_epoch"))
                    or _parse_epoch(existing.get("acquired_at")),
                    heartbeat_seq=next_seq,
                    pid=pid if pid is not None else existing.get("pid"),
                    host=host if host is not None else existing.get("host"),
                    process_start_token=(
                        process_start_token
                        if process_start_token is not None
                        else existing.get("process_start_token")
                    ),
                    workload=workload if workload is not None else existing.get("workload"),
                    lease_id=existing.get("lease_id"),
                    note=existing.get("note"),
                    token_probe=token_probe,
                )
                _write_json_atomic(meta_path, payload)
                return payload

        payload = _build_lock_payload(
            key,
            owner,
            eff_ttl,
            now=now,
            command=command,
            heartbeat_seq=0,
            pid=pid if pid is not None else default_pid,
            host=host,
            process_start_token=process_start_token,
            workload=workload,
            token_probe=token_probe,
        )
        _write_json_atomic(meta_path, payload)
        return payload


def renew_lock(
    device: str,
    *,
    owner: str | None = None,
    ttl_s: float = DEFAULT_TTL_S,
    ttl_seconds: float | None = None,
    lock_dir: str | Path | None = None,
    workload: str | None = None,
    token_probe: Callable[[int], str | None] | None = None,
) -> dict[str, Any]:
    """Update heartbeat metadata, increment `heartbeat_seq`, and extend `expires_at` on a live lock."""
    eff_ttl = float(ttl_seconds) if ttl_seconds is not None else float(ttl_s)
    if eff_ttl <= 0:
        raise LockError("lock ttl_s must be positive", reason="invalid_ttl")

    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    meta_path, mutex_path, _exec_path, quarantine_path = _paths_for(resolved, key)

    with _mutex(mutex_path):
        now = time.time()
        quarantine = _read_json_nofollow(quarantine_path)
        if _is_active_quarantine(quarantine, now=now):
            raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")

        existing = _read_json_nofollow(meta_path)
        if existing is None:
            raise LockError(f"device {key} is not locked", reason="not_locked")
        _validate_lock_payload(existing, meta_path)
        stale_reason = _detect_stale_reason(existing, now=now, token_probe=token_probe)
        if stale_reason is not None:
            quarantine = _persist_stale_quarantine(
                key=key,
                meta_path=meta_path,
                quarantine_path=quarantine_path,
                stale_reason=stale_reason,
                stale_holder=existing,
                existing_quarantine=quarantine,
                now=now,
            )
            raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")

        if owner is not None and existing.get("owner") != owner:
            raise LockError(
                f"device {key} is locked by {existing.get('owner')!r}, not {owner!r}",
                reason="owner_mismatch",
            )
        eff_owner = owner if owner is not None else str(existing.get("owner") or "")
        prev_seq = existing.get("heartbeat_seq")
        next_seq = (int(prev_seq) + 1) if isinstance(prev_seq, int) and not isinstance(prev_seq, bool) else 1
        existing_pid = existing.get("pid")
        payload = _build_lock_payload(
            key,
            eff_owner,
            eff_ttl,
            now=now,
            command=str(existing.get("command", "")),
            acquired_at=existing.get("acquired_at"),
            acquired_at_epoch=_parse_epoch(existing.get("acquired_at_epoch"))
            or _parse_epoch(existing.get("acquired_at")),
            heartbeat_seq=next_seq,
            pid=existing_pid if isinstance(existing_pid, int) and not isinstance(existing_pid, bool) else None,
            host=existing.get("host") if isinstance(existing.get("host"), str) else None,
            process_start_token=(
                existing.get("process_start_token")
                if isinstance(existing.get("process_start_token"), str)
                else None
            ),
            workload=workload if workload is not None else existing.get("workload"),
            lease_id=existing.get("lease_id"),
            note=existing.get("note"),
            token_probe=token_probe,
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


def _run_reconcile_probe(
    device_probe: Callable[..., Any],
    adb: Any,
) -> dict[str, Any]:
    try:
        sig = inspect.signature(device_probe)
        accepts_arg = any(
            p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
            for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_arg = adb is not None

    try:
        res = device_probe(adb) if accepts_arg else device_probe()
    except LockError:
        raise
    except Exception as exc:
        raise LockError(f"device reconciliation probe failed: {exc}", reason="reconcile_failed") from None

    if res is False:
        raise LockError("device reconciliation probe reported dirty device", reason="reconcile_failed")
    if isinstance(res, dict):
        if res.get("ok") is False:
            detail = res.get("error") or res.get("reason") or "dirty device"
            raise LockError(f"device reconciliation probe failed: {detail}", reason="reconcile_failed")
        return res
    return {"ok": True}


def reconcile_lock(
    device: str,
    *,
    owner: str,
    reason: str,
    lock_dir: str | Path | None = None,
    adb: Any = None,
    device_probe: Callable[..., Any] | None = None,
    pid_probe: Callable[[int], bool] | None = None,
    token_probe: Callable[[int], str | None] | None = None,
    busy_patterns: Sequence[str] = DEFAULT_BUSY_PROCESSES,
) -> dict[str, Any]:
    """Explicitly reconcile host+device state and clear dirty-device quarantine for the next clean `acquire`."""
    if not owner or not owner.strip():
        raise LockError("reconcile owner must be non-empty", reason="invalid_owner")
    if not reason or not reason.strip():
        raise LockError("reconcile reason must be non-empty", reason="invalid_reason")

    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    meta_path, mutex_path, exec_path, quarantine_path = _paths_for(resolved, key)
    reconcile_path = _reconcile_path_for(resolved, key)

    with _mutex(mutex_path):
        now = time.time()
        exec_fd = _open_nofollow_rw(exec_path)
        try:
            try:
                fcntl.flock(exec_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise LockError(
                    f"device {key} still has an active guarded process holding execution lock",
                    reason="active_holder",
                ) from None
            finally:
                try:
                    fcntl.flock(exec_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            os.close(exec_fd)

        quarantine = _read_json_nofollow(quarantine_path)
        existing = _read_json_nofollow(meta_path)
        if existing is not None:
            _validate_lock_payload(existing, meta_path)
            stale_reason = _detect_stale_reason(existing, now=now, token_probe=token_probe)
            if stale_reason is None:
                raise LockError(
                    f"device {key} has an active live lock held by {existing.get('owner')!r}",
                    reason="active_holder",
                )
            quarantine = _persist_stale_quarantine(
                key=key,
                meta_path=meta_path,
                quarantine_path=quarantine_path,
                stale_reason=stale_reason,
                stale_holder=existing,
                existing_quarantine=quarantine,
                now=now,
            )

        was_quarantined = _is_active_quarantine(quarantine, now=now)
        stale_holder = (
            quarantine.get("stale_holder")
            if isinstance(quarantine, dict) and isinstance(quarantine.get("stale_holder"), dict)
            else None
        )
        sanitized_q = _sanitize_lock_record(quarantine)
        cleared_reason = (
            str(sanitized_q.get("quarantine_reason") or sanitized_q.get("reason"))
            if isinstance(sanitized_q, dict) and (sanitized_q.get("quarantine_reason") or sanitized_q.get("reason"))
            else None
        )

        # Verify stale holder process is gone on this host before clearing quarantine.
        if stale_holder is not None:
            holder_host = stale_holder.get("host")
            holder_pid = stale_holder.get("pid")
            if (
                isinstance(holder_host, str)
                and holder_host == socket.gethostname()
                and isinstance(holder_pid, int)
                and not isinstance(holder_pid, bool)
            ):
                if pid_probe is not None:
                    still_alive = bool(pid_probe(holder_pid))
                elif holder_pid == os.getpid():
                    still_alive = False
                else:
                    tok = stale_holder.get("process_start_token")
                    tok_str = tok if isinstance(tok, str) and tok else None
                    still_alive = _is_same_host_pid_alive(holder_pid, tok_str, token_probe=token_probe)
                if still_alive:
                    raise LockError(
                        f"stale holder pid {holder_pid} on {holder_host} is still alive; stop it before reconciling",
                        reason="stale_holder_alive",
                    )

        probe_result: dict[str, Any]
        if device_probe is not None:
            probe_result = _run_reconcile_probe(device_probe, adb)
        elif adb is not None:
            busy = check_busy_processes(adb, patterns=busy_patterns)
            if busy:
                raise LockError(
                    f"device {key} still has busy processes running: {', '.join(busy)}",
                    reason="busy",
                )
            probe_result = {"ok": True, "checked_busy_processes": True, "busy": []}
        else:
            probe_result = {"ok": True, "checked_busy_processes": False}

        reconcile_record = {
            "schema": RECONCILE_SCHEMA,
            "device": key,
            "reconciled": True,
            "was_quarantined": was_quarantined,
            "owner": owner.strip(),
            "reason": redact_text(reason.strip()),
            "reconciled_at": _iso_utc(now),
            "reconciled_at_epoch": now,
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "cleared_quarantine_reason": redact_text(cleared_reason) if cleared_reason else None,
            "stale_holder": _sanitize_lock_record(stale_holder),
            "device_probe": _sanitize_lock_record(probe_result) or probe_result,
        }
        _write_json_atomic(reconcile_path, reconcile_record)
        _assert_not_symlink(quarantine_path)
        quarantine_path.unlink(missing_ok=True)
        return reconcile_record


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
    workload: str | None = None,
    check_busy: bool = True,
    busy_patterns: Sequence[str] = DEFAULT_BUSY_PROCESSES,
    no_lock: bool = False,
) -> Iterator[dict[str, Any] | None]:
    """Cooperative whole-device execution guard for mutating GPU, Edge TPU, `freesched`, and UI operations.

    - Transitions expired or dead-PID holders into dirty-device `quarantined` state (never blind takeover).
    - Refuses active quarantines and live locks held by other owners (`LockError`, exit 4).
    - Reuses a live lock already held by `owner` without releasing it on exit.
    - Otherwise acquires a lock for this guard and releases it on exit.
    - Holds `LOCK_SH` on `.<device>.exec.lock` for the duration of the guarded block.
    - Only a matching live lease may drive or stop a running UI workload.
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
        existing = _read_json_nofollow(meta_path)
        if existing is not None:
            _validate_lock_payload(existing, meta_path)
            stale_reason = _detect_stale_reason(existing, now=now)
            if stale_reason is not None:
                quarantine = _persist_stale_quarantine(
                    key=key,
                    meta_path=meta_path,
                    quarantine_path=quarantine_path,
                    stale_reason=stale_reason,
                    stale_holder=existing,
                    existing_quarantine=quarantine,
                    now=now,
                )
                raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")

        if _is_active_quarantine(quarantine, now=now):
            raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")

        if existing is not None:
            if owner is not None and existing.get("owner") == owner:
                lock_info = _sanitize_lock_record(existing) or existing
            else:
                raise LockError(
                    f"device {key} is locked by {existing.get('owner')!r} until {existing.get('expires_at')}",
                    reason="locked",
                )
        else:
            lock_info = _build_lock_payload(key, eff_owner, ttl_s, now=now, command=command, workload=workload)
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
            try:
                busy = check_busy_processes(adb, patterns=busy_patterns)
            except AdbError as exc:
                raise LockError(f"busy process check failed: {exc}", reason="busy_check_failed") from None
            # A newly supplied owner name alone is not a lease. Never exempt compute jobs.
            if not acquired_by_guard and command in _UI_COMMANDS:
                busy = [name for name in busy if name not in _UI_PROCESSES]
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
