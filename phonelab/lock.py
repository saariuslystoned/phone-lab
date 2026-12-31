"""Cooperative single-host device locks, authority checks, exclusive leases, quiescence, and quarantine.

Cooperative coordination model (D3):
- All CLI, legacy lock, and SSH clients share the same per-device kernel lock (`fcntl.flock`)
  and ownership metadata under the local lock directory on the transport-owning host.
- This is cooperative coordination among `phonelab` callers, NOT protection against
  independent raw `adb` clients talking directly to the ADB server.

Strict lock acquisition ordering (deadlock-free):
1. `.<device>.exec.lock`   — outermost exclusive lease execution lock (`LOCK_EX`).
2. `.<device>.lock`        — short-lived metadata mutex (`LOCK_EX`) for atomic JSON updates.
3. `.<device>.uiauto.lock` — per-device UiAutomation serialization lock (`LOCK_EX`), safely
                             acquirable inside an already-held lease.
"""
from __future__ import annotations

import contextvars
import ctypes
import errno
import fcntl
import hashlib
import hmac
import inspect
import io
import json
import math
import os
import random
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from .adb import AdbError, device_tag, redact_text
from .handoff import OWNER_HANDOFF_EXIT_CODE, WAIT_RESTORE, OwnerHandoff

LOCK_EXIT_CODE = 4
_ACTIVE_GUARD_TOKEN: contextvars.ContextVar[tuple[str, int, str] | None] = contextvars.ContextVar(
    "phonelab_active_guard_token", default=None
)
LOCK_SCHEMA = "smoky.device-lock.v1"
QUARANTINE_SCHEMA = "smoky.device-quarantine.v1"
RECONCILE_SCHEMA = "smoky.device-reconcile.v1"
ACCEPTED_SCHEMAS = ("smoky.device-lock.v1", "phone-lab.device-lock.v1")
DEFAULT_TTL_S = 1800.0
DEFAULT_SHORT_LEASE_TTL_S = 60.0
DEFAULT_WAIT_TIMEOUT_S = 30.0
DEFAULT_KILL_GRACE_S = 5.0
ACQUIRE_POLL_MAX_S = 1.0

ENV_LEASE_TOKEN = "PHONELAB_LEASE_TOKEN"
ENV_LEASE_GENERATION = "PHONELAB_LEASE_GENERATION"
ENV_LEASE_OWNER = "PHONELAB_LEASE_OWNER"
ENV_LEASE_DEVICE = "PHONELAB_LEASE_DEVICE"
ENV_LEASE_PGID = "PHONELAB_LEASE_PGID"
ENV_LOCK_WAIT_S = "PHONELAB_LOCK_WAIT_S"
ENV_SESSION_JOURNAL_ID = "PHONELAB_SESSION_JOURNAL_ID"

VALID_LEASE_PHASES = frozenset({"idle", "ui", "compute"})
NETWORK_FS_TYPES = frozenset(
    {
        "nfs",
        "nfs4",
        "cifs",
        "smbfs",
        "smb",
        "afs",
        "sshfs",
        "fuse.sshfs",
        "glusterfs",
        "ceph",
        "lustre",
        "ncpfs",
        "davfs",
        "webdav",
        "fuse.rclone",
        "fuse.s3fs",
        "9p",
        "osxfuse",
        "macfuse",
        "fuse.gvfsd-fuse",
        "vboxsf",
    }
)
_NETWORK_FS_PREFIXES = ("nfs", "smb", "cifs")
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_LOCAL_HOST_ALIASES = _LOCAL_HOSTS | {"local"}
# Suffixes that DHCP and mDNS add to, or drop from, one machine's name. A real domain is never ignored.
_LOCAL_ONLY_SUFFIXES = (".local", ".localdomain", ".lan", ".home.arpa")
_MACHINE_ID_PATHS = ("/etc/machine-id", "/var/lib/dbus/machine-id")
_MACHINE_ID_RE = re.compile(r"(?!0{32})[0-9a-f]{32}")
_INITIAL_PID_NAMESPACE = "pid:[4026531836]"  # PROC_PID_INIT_INO; every container has another one
_LOCAL_SOCKET_PREFIXES = ("localfilesystem:", "localabstract:", "localreserved:")
_SECRET_RECORD_KEYS = frozenset({"lease_token", "token", "token_sha256"})

_UI_PROCESSES = ("dolphin", "winlator", "egggame")
DEFAULT_BUSY_PROCESSES = ("llama-bench", "llama-server", *_UI_PROCESSES)
# ActivityManager oom_score_adj bands for the previous app and cached apps. The 800s are left out: they mark
# apps that still have a started service.
_IDLE_APP_ADJ_BANDS = (range(700, 800), range(900, 1000))
_UI_COMMANDS = {"tap", "double-tap", "drag", "swipe", "key", "dismiss-modals", "force-stop"}

_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DARWIN_MOUNT_RE = re.compile(r"^.+?\s+on\s+(.+?)\s+\(([^,)]+)")
_NON_WS_CTL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class LockError(Exception):
    """Device is locked, quarantined, busy, or lock authority/metadata is unsafe. Maps to CLI exit 4."""

    exit_code = LOCK_EXIT_CODE

    def __init__(
        self,
        message: str,
        *,
        reason: str = "locked",
        retryable: bool | None = None,
        suggestion: str | None = None,
        next_action: str | None = None,
        exit_code: int | None = None,
        holder: Mapping[str, Any] | None = None,
        waited_ms: int | None = None,
    ) -> None:
        super().__init__(redact_text(message))
        self.reason = reason
        self.retryable = retryable
        self.suggestion = suggestion
        self.next_action = next_action
        self.holder = dict(holder) if holder is not None else None
        self.waited_ms = int(waited_ms) if waited_ms is not None else None
        if exit_code is not None:
            self.exit_code = int(exit_code)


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


def _aux_paths_for(lock_dir: Path, device: str) -> tuple[Path, Path, Path]:
    """Return `(token_path, gen_path, uiauto_lock_path)` for `device`."""
    key = _sanitize_key(device)
    return (
        lock_dir / f".{key}.token",
        lock_dir / f".{key}.gen",
        lock_dir / f".{key}.uiauto.lock",
    )


def _local_host_id() -> str:
    """Return this host's identity: an explicit `PHONELAB_HOST`, else the OS hostname."""
    declared = os.environ.get("PHONELAB_HOST", "").strip()
    # "local" and "localhost" mean "whichever host this is", so they identify nothing.
    if declared and declared.casefold() not in _LOCAL_HOST_ALIASES:
        return declared
    return socket.gethostname().strip()


def _read_machine_id() -> str | None:
    """Return the OS machine identity, or None when there is none that names exactly one host."""
    if sys.platform == "darwin":

        class _Timespec(ctypes.Structure):
            _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]

        raw = (ctypes.c_ubyte * 16)()
        try:
            failed = ctypes.CDLL(None).gethostuuid(raw, ctypes.byref(_Timespec(1, 0)))
        except (OSError, AttributeError):
            return None
        return bytes(raw).hex() if not failed and any(raw) else None
    try:
        # Containers often share their image's machine ID, so there it does not tell hosts apart.
        if os.readlink("/proc/self/ns/pid") != _INITIAL_PID_NAMESPACE:
            return None
    except OSError:
        return None
    for path in _MACHINE_ID_PATHS:
        try:
            text = Path(path).read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            continue
        if _MACHINE_ID_RE.fullmatch(text):
            return text
    return None


def _local_host_fingerprint() -> str | None:
    """Return a keyed, truncated hash of the machine identity. The identity itself is never stored or shown.

    There is no hostname fallback: hostnames change, and a fingerprint that changes with them proves nothing.
    """
    machine_id = _read_machine_id()
    if machine_id is None:
        return None
    return hmac.new(b"phonelab.host-fingerprint.v1", machine_id.encode("ascii"), hashlib.sha256).hexdigest()[:32]


def _fingerprint_for(*hosts: str | None) -> str | None:
    """Return the fingerprint for a new record, but only when every given host name is this host."""
    if all(host is None or _authority_host_matches(host) for host in hosts):
        return _local_host_fingerprint()
    return None


def _compare_fingerprint(record: Mapping[str, Any]) -> bool | None:
    """Return whether `record` was written by this machine, or None when either side is unknown."""
    recorded = record.get("host_fingerprint")
    if not isinstance(recorded, str) or not recorded:
        return None
    local = _local_host_fingerprint()
    return None if local is None else recorded == local


def _is_local_holder(record: Mapping[str, Any]) -> bool:
    """True when the PIDs in `record` belong to this host."""
    host = record.get("host")
    if not isinstance(host, str) or not host:
        return False
    same_machine = _compare_fingerprint(record)
    return same_machine if same_machine is not None else host in (_local_host_id(), socket.gethostname())


def _is_loopback_host(host: str) -> bool:
    clean = host.strip().strip("[]").casefold()
    return clean in _LOCAL_HOSTS


def check_adb_server_authority(env: Mapping[str, str] | None = None) -> None:
    """Reject foreign (non-local) ADB server targets (D3 single-host authority)."""
    eff_env = os.environ if env is None else env
    server_host = (eff_env.get("ANDROID_ADB_SERVER_HOST") or "").strip()
    if server_host and not _is_loopback_host(server_host):
        raise LockError(
            "refusing foreign ANDROID_ADB_SERVER_HOST; execute phonelab on the transport-owning host",
            reason="foreign_adb_server",
            retryable=False,
            next_action="unset ANDROID_ADB_SERVER_HOST or run phonelab directly on the authoritative host",
        )
    sock = (eff_env.get("ADB_SERVER_SOCKET") or "").strip()
    if not sock:
        return
    sock_low = sock.casefold()
    if sock_low.startswith(_LOCAL_SOCKET_PREFIXES):
        return
    if sock_low.startswith("tcp:"):
        target = sock[4:].strip()
        if target.startswith("["):
            host_part, sep, _rest = target[1:].partition("]")
            if sep and _is_loopback_host(host_part):
                return
        elif ":" in target:
            host_part = target.rsplit(":", 1)[0]
            if _is_loopback_host(host_part):
                return
        elif _is_loopback_host(target):
            return
    raise LockError(
        "refusing foreign ADB_SERVER_SOCKET; execute phonelab on the transport-owning host",
        reason="foreign_adb_server",
        retryable=False,
        next_action="unset ADB_SERVER_SOCKET (or point to localhost) and run on the authoritative host",
    )


def _longest_mount_fs_type(target: Path, entries: Sequence[tuple[str, str]]) -> str | None:
    """Return fstype for the longest mountpoint prefix matching `target`."""
    resolved = os.path.realpath(str(target))
    best_len = -1
    best_fs: str | None = None
    for mount_point, fs_type in entries:
        mp = mount_point.rstrip("/") or "/"
        if mp == "/" or resolved == mp or resolved.startswith(mp + "/"):
            if len(mp) > best_len:
                best_len = len(mp)
                best_fs = fs_type.casefold()
    return best_fs


def _parse_proc_mounts(text: str) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            mp = parts[1].replace("\\040", " ").replace("\\011", "\t")
            entries.append((mp, parts[2]))
    return entries


def _parse_darwin_mount(text: str) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for line in text.splitlines():
        match = _DARWIN_MOUNT_RE.match(line.strip())
        if match:
            entries.append((match.group(1), match.group(2).strip()))
    return entries


def detect_mount_fs_type(path: Path) -> str | None:
    """Best-effort local filesystem type probe for `path` (or its nearest existing ancestor)."""
    probe_target = path.expanduser()
    while not probe_target.exists() and probe_target.parent != probe_target:
        probe_target = probe_target.parent
    proc_mounts = Path("/proc/mounts")
    if proc_mounts.is_file():
        try:
            text = proc_mounts.read_text(encoding="utf-8", errors="replace")
            return _longest_mount_fs_type(probe_target, _parse_proc_mounts(text))
        except OSError:
            return None
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["/sbin/mount"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return _longest_mount_fs_type(probe_target, _parse_darwin_mount(proc.stdout))
        except (OSError, subprocess.TimeoutExpired):
            return None
    return None


def _is_network_fs_type(fs_type: str | None) -> bool:
    if not fs_type:
        return False
    low = fs_type.strip().casefold()
    if low in NETWORK_FS_TYPES:
        return True
    return low.startswith(_NETWORK_FS_PREFIXES)


def check_lock_fs_local(
    lock_dir: Path,
    *,
    fs_type_probe: Callable[[Path], str | None] | None = None,
) -> None:
    """Reject lock directories mounted on network filesystems (D3 single-host authority)."""
    probe = fs_type_probe or detect_mount_fs_type
    fs_type = probe(lock_dir)
    if _is_network_fs_type(fs_type):
        raise LockError(
            f"refusing network filesystem ({fs_type}) for device lock directory; use a local filesystem",
            reason="network_fs",
            retryable=False,
            next_action="set PHONELAB_LOCK_DIR to a local filesystem path on the authoritative host",
        )


def _strip_local_suffix(host: str) -> str:
    clean = host.strip().rstrip(".").casefold()
    for suffix in _LOCAL_ONLY_SUFFIXES:
        if clean.endswith(suffix) and clean != suffix:
            return clean[: -len(suffix)]
    return clean


def _macos_host_aliases() -> list[str]:
    """Return the names macOS gives this host apart from `gethostname()`, which DHCP can override."""
    if sys.platform != "darwin":
        return []
    names: list[str] = []
    for key in ("LocalHostName", "HostName"):
        try:
            proc = subprocess.run(
                ["/usr/sbin/scutil", "--get", key], capture_output=True, text=True, timeout=3.0, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode == 0 and proc.stdout.strip():
            names.append(proc.stdout.strip())
    return names


def _authority_host_matches(
    target: str,
    *,
    local_host: str | None = None,
    allow_local_alias: bool = False,
) -> bool:
    """Compare host names. An explicit `local_host` must match exactly; no alias of this host applies."""
    clean = target.strip().casefold()
    if not clean:
        return True
    if allow_local_alias and clean in _LOCAL_HOST_ALIASES:
        return True
    eff_local = (local_host or _local_host_id()).strip().casefold()
    if clean == eff_local:
        return True
    if local_host is not None:
        return False
    hostname = socket.gethostname().strip().casefold()
    env_host = os.environ.get("PHONELAB_HOST", "").strip().casefold()
    if clean in {hostname, hostname.split(".", 1)[0], env_host}:
        return True
    base = _strip_local_suffix(clean)
    if base in (_strip_local_suffix(eff_local), _strip_local_suffix(hostname)):
        return True
    return any(base == _strip_local_suffix(alias) for alias in _macos_host_aliases())


def _record_authority_matches(
    record: Mapping[str, Any],
    *,
    lock_root: Path | None = None,
    local_host: str | None = None,
) -> bool:
    """True when this host is the authority for a lock or journal record.

    A fingerprint outranks the hostname, which can change under a live lease and can be shared by two
    machines. It admits a renamed host only for a record read from `lock_root` on a local filesystem.
    """
    auth = record.get("authority_host")
    if not isinstance(auth, str) or not auth.strip():
        return True
    if local_host is not None:
        return _authority_host_matches(auth, local_host=local_host)
    if auth.strip().casefold() == os.environ.get("PHONELAB_HOST", "").strip().casefold():
        return True
    same_machine = _compare_fingerprint(record)
    if same_machine is False:
        return False
    if _authority_host_matches(auth):
        return True
    if not same_machine or lock_root is None:
        return False
    fs_type = detect_mount_fs_type(lock_root)
    return fs_type is not None and not _is_network_fs_type(fs_type)


def check_authority_host(
    *,
    pool_host: str | None = None,
    existing_lock: Mapping[str, Any] | None = None,
    local_host: str | None = None,
    lock_root: Path | None = None,
) -> None:
    """Reject conflicting authority hosts between pool config, live lock metadata, and local host.

    `lock_root` is the directory `existing_lock` was read from. A pool host is matched by name only.
    """
    eff_local = (local_host or _local_host_id()).strip()
    if pool_host and pool_host.strip() and not _authority_host_matches(
        pool_host, local_host=local_host, allow_local_alias=True
    ):
        raise LockError(
            f"authority conflict: device pool host {pool_host.strip()!r} != local host {eff_local!r}",
            reason="authority_conflict",
            retryable=False,
            next_action=f"execute phonelab directly on authoritative host {pool_host.strip()!r}",
        )
    if existing_lock is not None and not _record_authority_matches(
        existing_lock, lock_root=lock_root, local_host=local_host
    ):
        auth = str(existing_lock["authority_host"]).strip()
        raise LockError(
            f"authority conflict: lock belongs to host {auth!r}, not local host {eff_local!r}",
            reason="authority_conflict",
            retryable=False,
            next_action=f"execute phonelab directly on authoritative host {auth!r}",
        )


def validate_authority(
    lock_dir: Path,
    *,
    pool_host: str | None = None,
    existing_lock: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    fs_type_probe: Callable[[Path], str | None] | None = None,
    local_host: str | None = None,
) -> None:
    """Run all D3 single-host authority checks."""
    check_adb_server_authority(env)
    check_lock_fs_local(lock_dir, fs_type_probe=fs_type_probe)
    check_authority_host(
        pool_host=pool_host, existing_lock=existing_lock, local_host=local_host, lock_root=lock_dir
    )


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _write_private_text_atomic(path: Path, content: str) -> None:
    _assert_not_symlink(path)
    encoded = content.encode("utf-8")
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


def _read_private_text(path: Path) -> str | None:
    _assert_not_symlink(path)
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise LockError(f"lock file must not be a symlink: {path.name}", reason="symlink") from None
        raise
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        return fh.read().strip()


def _read_current_generation(gen_path: Path, existing_lock: Mapping[str, Any] | None = None) -> int:
    gen = 0
    raw = _read_private_text(gen_path)
    if raw:
        try:
            parsed = int(raw)
            if parsed > gen:
                gen = parsed
        except ValueError:
            raise LockError(f"corrupt generation counter in {gen_path.name}", reason="corrupt") from None
    if existing_lock is not None:
        meta_gen = existing_lock.get("generation")
        if isinstance(meta_gen, int) and not isinstance(meta_gen, bool) and meta_gen > gen:
            gen = meta_gen
    return gen


def _next_generation(gen_path: Path, existing_lock: Mapping[str, Any] | None = None) -> int:
    """Increment and persist the monotonic generation counter (`0o600`, atomic)."""
    next_gen = _read_current_generation(gen_path, existing_lock) + 1
    _write_private_text_atomic(gen_path, f"{next_gen}\n")
    return next_gen


def _parse_int_env(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def _read_env_credentials(
    device_key: str,
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, int | None, str | None, int | None]:
    """Read `(token, generation, owner, pgid)` from lease env vars when scoped to `device_key`."""
    eff_env = os.environ if env is None else env
    env_dev = (eff_env.get(ENV_LEASE_DEVICE) or "").strip()
    if env_dev and _sanitize_key(env_dev) != _sanitize_key(device_key):
        return (None, None, None, None)
    token = (eff_env.get(ENV_LEASE_TOKEN) or "").strip() or None
    generation = _parse_int_env(eff_env.get(ENV_LEASE_GENERATION))
    owner = (eff_env.get(ENV_LEASE_OWNER) or "").strip() or None
    pgid = _parse_int_env(eff_env.get(ENV_LEASE_PGID))
    return (token, generation, owner, pgid)


def _verify_lease_credentials(
    device: str,
    existing: Mapping[str, Any],
    *,
    owner: str | None = None,
    token: str | None = None,
    generation: int | None = None,
    require_credentials: bool = False,
) -> None:
    """Verify owner, private token digest (constant-time), and monotonic generation."""
    if owner is not None and existing.get("owner") != owner:
        raise LockError(
            f"device {device} is locked by {existing.get('owner')!r}, not {owner!r}",
            reason="owner_mismatch",
            retryable=False,
        )
    strict = bool(require_credentials or existing.get("require_credentials"))
    stored_gen = existing.get("generation")
    stored_digest = existing.get("token_sha256")
    if generation is not None:
        if not isinstance(stored_gen, int) or isinstance(stored_gen, bool) or int(generation) != stored_gen:
            raise LockError(
                f"lease generation mismatch for device {device}",
                reason="generation_mismatch",
                retryable=False,
                next_action="re-acquire the lease or re-read current generation",
            )
    elif strict and isinstance(stored_gen, int) and not isinstance(stored_gen, bool):
        raise LockError(
            f"device {device} lease requires matching {ENV_LEASE_GENERATION}",
            reason="generation_mismatch",
            retryable=False,
            next_action=f"pass the active lease {ENV_LEASE_TOKEN} and {ENV_LEASE_GENERATION}",
        )
    if token is not None:
        if not isinstance(stored_digest, str) or not stored_digest:
            raise LockError(
                f"device {device} lease does not accept token credentials",
                reason="invalid_credentials",
                retryable=False,
            )
        if not secrets.compare_digest(_token_digest(token), stored_digest):
            raise LockError(
                f"invalid lease credential for device {device}",
                reason="invalid_credentials",
                retryable=False,
                next_action=f"provide the matching private lease credential via {ENV_LEASE_TOKEN}",
            )
    elif strict and isinstance(stored_digest, str) and stored_digest:
        raise LockError(
            f"device {device} lease requires matching private credential ({ENV_LEASE_TOKEN})",
            reason="invalid_credentials",
            retryable=False,
            next_action=f"run nested commands inside `phonelab lock run` or supply {ENV_LEASE_TOKEN}",
        )


def _acquire_flock_with_deadline(
    fd: int,
    lock_flags: int,
    *,
    wait_timeout_s: float = 0.0,
    cancel_event: threading.Event | None = None,
    poll_interval_s: float = 0.02,
    max_interval_s: float = 0.25,
) -> int:
    """Deadline-bounded non-blocking `flock` loop with jittered backoff (no FIFO ticket queue)."""
    t0 = time.monotonic()
    deadline = t0 + max(0.0, float(wait_timeout_s))
    delay = max(0.005, float(poll_interval_s))
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise LockError("cancelled while waiting for device lock", reason="cancelled", retryable=True)
        try:
            fcntl.flock(fd, lock_flags | fcntl.LOCK_NB)
            return max(0, int((time.monotonic() - t0) * 1000))
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LockError(
                    "timed out waiting for exclusive device lock"
                    if wait_timeout_s > 0
                    else "device has an exclusive execution lock",
                    reason="timeout" if wait_timeout_s > 0 else "locked",
                    retryable=True,
                ) from None
            sleep_s = min(remaining, delay * random.uniform(0.8, 1.2))
            if cancel_event is not None:
                cancel_event.wait(timeout=sleep_s)
            else:
                time.sleep(sleep_s)
            delay = min(max_interval_s, delay * 1.5)


def _is_exec_lock_held(exec_path: Path) -> bool:
    """Non-destructively probe whether another open file description holds `exec.lock`."""
    if not exec_path.exists():
        return False
    _assert_not_symlink(exec_path)
    try:
        fd = os.open(exec_path, os.O_RDWR | _NOFOLLOW)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


def _record_is_nested_match(
    device: str,
    existing: Mapping[str, Any],
    *,
    owner: str | None = None,
    token: str | None = None,
    generation: int | None = None,
) -> bool:
    """True when caller presents valid token + generation matching the live lease for `device`."""
    if not token or generation is None:
        return False
    try:
        _verify_lease_credentials(
            device,
            existing,
            owner=owner,
            token=token,
            generation=generation,
            require_credentials=True,
        )
    except LockError:
        return False
    return True


def is_session_owned_helper(
    existing_lock: Mapping[str, Any] | None,
    *,
    device: str = "",
    owner: str | None = None,
    token: str | None = None,
    generation: int | None = None,
    pid: int | None = None,
    pgid: int | None = None,
) -> bool:
    """Return True only when caller is demonstrably owned by the live lease holder session."""
    if not existing_lock:
        return False
    eff_pid = os.getpid() if pid is None else int(pid)
    eff_pgid = os.getpgrp() if pgid is None else int(pgid)
    holder_pid = existing_lock.get("pid")
    holder_pgid = existing_lock.get("managed_pgid") or existing_lock.get("pgid")
    if existing_lock.get("host") and not _is_local_holder(existing_lock):
        return False

    # Leases requiring credentials (lock run / auto short lease) demand exact token + generation.
    if existing_lock.get("require_credentials"):
        if not token or generation is None:
            return False
        if not _record_is_nested_match(device, existing_lock, owner=owner, token=token, generation=generation):
            return False
        if isinstance(holder_pgid, int) and not isinstance(holder_pgid, bool) and eff_pgid == holder_pgid:
            return True
        if isinstance(holder_pid, int) and not isinstance(holder_pid, bool) and (
            eff_pid == holder_pid or os.getppid() == holder_pid
        ):
            return True
        return False

    # Legacy persistent leases: if credentials are supplied, verify them strictly.
    if token is not None or generation is not None:
        if not _record_is_nested_match(device, existing_lock, owner=owner, token=token, generation=generation):
            return False
        return True

    # Owner-name-only reuse requires matching owner AND matching live same-host session PID/PGID,
    # except TTL-only leases (explicit `pid: null`), which have no process to match.
    if owner is None or existing_lock.get("owner") != owner:
        return False
    if "pid" in existing_lock and holder_pid is None and holder_pgid is None:
        return True
    if isinstance(holder_pid, int) and not isinstance(holder_pid, bool):
        if eff_pid == holder_pid or os.getppid() == holder_pid:
            return True
    if isinstance(holder_pgid, int) and not isinstance(holder_pgid, bool) and eff_pgid == holder_pgid:
        return True
    return False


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
        val = float(value)
        return val if math.isfinite(val) else None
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


def _normalize_stage(stage: str | None) -> str | None:
    """Strip ASCII control chars/newlines, collapse whitespace, redact, and truncate to 128 chars."""
    if stage is None:
        return None
    cleaned = _NON_WS_CTL_RE.sub("", str(stage))
    collapsed = " ".join(cleaned.split())
    if not collapsed:
        return None
    redacted = redact_text(collapsed).strip()
    if not redacted:
        return None
    return redacted[:128].strip() or None


def _validate_epoch_representable(val: float, label: str) -> float:
    try:
        _iso_utc(val)
    except (OverflowError, OSError, ValueError):
        raise LockError(
            f"{label} is out of representable UTC range",
            reason="invalid_eta",
            retryable=False,
            exit_code=2,
        ) from None
    return val


def _resolve_expected_finish_epoch(
    *,
    now: float,
    eta_s: float | None = None,
    expected_finish_epoch: float | None = None,
    expected_finish_at: str | None = None,
) -> float | None:
    """Validate and resolve optional expected-finish inputs into a UTC epoch timestamp."""
    if eta_s is not None:
        if isinstance(eta_s, bool) or not isinstance(eta_s, (int, float)):
            raise LockError(
                "eta_s must be a finite non-negative number",
                reason="invalid_eta",
                retryable=False,
                exit_code=2,
            )
        val = float(eta_s)
        if not math.isfinite(val) or val < 0:
            raise LockError(
                "eta_s must be a finite non-negative number",
                reason="invalid_eta",
                retryable=False,
                exit_code=2,
            )
        return _validate_epoch_representable(float(now) + val, "eta_s")
    if expected_finish_epoch is not None:
        if isinstance(expected_finish_epoch, bool) or not isinstance(expected_finish_epoch, (int, float)):
            raise LockError(
                "expected_finish_epoch must be a finite number",
                reason="invalid_eta",
                retryable=False,
                exit_code=2,
            )
        val = float(expected_finish_epoch)
        if not math.isfinite(val):
            raise LockError(
                "expected_finish_epoch must be a finite number",
                reason="invalid_eta",
                retryable=False,
                exit_code=2,
            )
        return _validate_epoch_representable(val, "expected_finish_epoch")
    if expected_finish_at is not None:
        if isinstance(expected_finish_at, str) and not expected_finish_at.strip():
            return None
        parsed = _parse_epoch(expected_finish_at) if isinstance(expected_finish_at, str) else None
        if parsed is None or not math.isfinite(parsed):
            raise LockError(
                "expected_finish_at must be a valid ISO-8601 timestamp",
                reason="invalid_eta",
                retryable=False,
                exit_code=2,
            )
        return _validate_epoch_representable(parsed, "expected_finish_at")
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
    holder_pid = data.get("pid")
    same_host = data.get("host") == current_host if current_host is not None else _is_local_holder(data)
    if (
        same_host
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
    stage: str | None = None,
    expected_finish_at: str | None = None,
    expected_finish_epoch: float | None = None,
    lease_id: str | None = None,
    note: str | None = None,
    generation: int | None = None,
    token_sha256: str | None = None,
    authority_host: str | None = None,
    require_credentials: bool = False,
    mode: str = "persistent",
    phase: str = "idle",
    managed_pgid: int | None = None,
    pgid: int | None = None,
    token_probe: Callable[[int], str | None] | None = None,
    host_fingerprint: str | None = None,
) -> dict[str, Any]:
    acq_epoch = acquired_at_epoch if acquired_at_epoch is not None else now
    acq_iso = acquired_at or _iso_utc(acq_epoch)
    hb_iso = _iso_utc(now)
    eff_ttl = float(ttl_s)
    exp_epoch = now + eff_ttl
    eff_pid = int(pid) if pid is not None else None
    eff_host = host if host is not None else _local_host_id()
    eff_authority = authority_host if authority_host is not None else eff_host
    eff_token = process_start_token
    if eff_token is None and eff_pid is not None and _is_local_holder(
        {"host": eff_host, "host_fingerprint": host_fingerprint}
    ):
        probe = token_probe or _get_process_start_token
        eff_token = probe(eff_pid)
    minutes_raw = eff_ttl / 60.0
    ttl_minutes: int | float = (
        int(minutes_raw) if minutes_raw.is_integer() and minutes_raw >= 1 else max(round(minutes_raw, 3), 0.001)
    )
    payload: dict[str, Any] = {
        "schema": LOCK_SCHEMA,
        "device": device,
        "owner": owner,
        "pid": eff_pid,
        "host": eff_host,
        "authority_host": eff_authority,
        "process_start_token": eff_token,
        "workload": workload,
        "phase": phase if phase in VALID_LEASE_PHASES else "idle",
        "mode": mode,
        "require_credentials": bool(require_credentials),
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
    if generation is not None:
        payload["generation"] = int(generation)
    if token_sha256:
        payload["token_sha256"] = token_sha256
    if pgid is not None:
        payload["pgid"] = int(pgid)
    if isinstance(host_fingerprint, str) and host_fingerprint:
        payload["host_fingerprint"] = host_fingerprint
    if managed_pgid is not None:
        payload["managed_pgid"] = int(managed_pgid)
    norm_stage = _normalize_stage(stage)
    if norm_stage is not None:
        payload["stage"] = norm_stage
    fin_ep = _resolve_expected_finish_epoch(
        now=now,
        expected_finish_epoch=expected_finish_epoch,
        expected_finish_at=expected_finish_at,
    )
    if fin_ep is not None:
        payload["expected_finish_at"] = _iso_utc(fin_ep)
        payload["expected_finish_epoch"] = fin_ep
    return payload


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
        return {
            k: _scrub_value(v, secrets_seq, key=str(k))
            for k, v in value.items()
            if str(k).lower() not in _SECRET_RECORD_KEYS
        }
    return value


def _sanitize_lock_record(data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Scrub serial-bearing fields (`adb_serial`, `serial`, etc.) and inline endpoints from lock metadata."""
    if data is None:
        return None
    found: list[str] = []
    _extract_serials(data, found)
    return _scrub_value(data, tuple(found))


def _first_parsed_epoch(record: Mapping[str, Any], *keys: str) -> float | None:
    for key in keys:
        parsed = _parse_epoch(record.get(key))
        if parsed is not None:
            return parsed
    return None


def _build_holder_wait_metadata(existing: Mapping[str, Any] | None, *, now: float) -> dict[str, Any] | None:
    """Build sanitized holder wait/ETA metadata for lock status and contention diagnostics."""
    if not existing:
        return None
    sanitized = _sanitize_lock_record(dict(existing))
    if not sanitized:
        return None

    exp_ep = _expiry_epoch(sanitized)
    expires_in_s = round(max(0.0, exp_ep - now), 3) if exp_ep is not None else None
    fin_ep = _first_parsed_epoch(sanitized, "expected_finish_epoch", "expected_finish_at")

    if fin_ep is not None:
        eta_s: float | None = round(max(0.0, fin_ep - now), 3)
        eta_overrun_s = round(max(0.0, now - fin_ep), 3)
        eta_source: str | None = "expected_finish"
        expected_finish_at: str | None = _iso_utc(fin_ep)
        expected_finish_epoch: float | None = fin_ep
        suggested_wait_s: float | None = eta_s if eta_s > 0 else None
    elif exp_ep is not None:
        eta_s = expires_in_s
        eta_overrun_s = round(max(0.0, now - exp_ep), 3)
        eta_source = "lease_expiry"
        expected_finish_at = None
        expected_finish_epoch = None
        suggested_wait_s = expires_in_s if (expires_in_s is not None and expires_in_s > 0) else None
    else:
        eta_s = None
        eta_overrun_s = 0.0
        eta_source = None
        expected_finish_at = None
        expected_finish_epoch = None
        suggested_wait_s = None

    hb_ep = _first_parsed_epoch(
        sanitized,
        "heartbeat_at_epoch",
        "heartbeat_at",
        "acquired_at_epoch",
        "acquired_at",
    )
    heartbeat_age_s = round(max(0.0, now - hb_ep), 3) if hb_ep is not None else None
    expires_at = sanitized.get("expires_at") or (_iso_utc(exp_ep) if exp_ep is not None else None)

    return {
        "owner": sanitized.get("owner"),
        "workload": sanitized.get("workload"),
        "phase": sanitized.get("phase"),
        "stage": _normalize_stage(sanitized.get("stage")),
        "mode": sanitized.get("mode"),
        "generation": sanitized.get("generation"),
        "command": sanitized.get("command"),
        "acquired_at": sanitized.get("acquired_at"),
        "heartbeat_at": sanitized.get("heartbeat_at"),
        "heartbeat_age_s": heartbeat_age_s,
        "expires_at": expires_at,
        "expires_in_s": expires_in_s,
        "expected_finish_at": expected_finish_at,
        "expected_finish_epoch": expected_finish_epoch,
        "eta_s": eta_s,
        "eta_overrun_s": eta_overrun_s,
        "eta_source": eta_source,
        "suggested_wait_s": suggested_wait_s,
    }


def _read_live_holder_metadata(
    meta_path: Path,
    mutex_path: Path,
    *,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Safely read sanitized holder metadata under metadata mutex (never hold exec.lock when calling)."""
    try:
        with _mutex(mutex_path):
            data = _read_json_nofollow(meta_path)
    except (LockError, OSError):
        return None
    eff_now = time.time() if now is None else now
    return _build_holder_wait_metadata(data, now=eff_now)


def _format_holder_wait_detail(holder: Mapping[str, Any] | None) -> tuple[str, str | None]:
    """Return `(compact_detail, next_action)` summarizing the active lock holder for callers."""
    if not holder:
        return ("", None)
    parts: list[str] = []
    if holder.get("owner"):
        parts.append(f"owner={holder['owner']}")
    if holder.get("stage"):
        parts.append(f"stage={holder['stage']}")
    if holder.get("workload"):
        parts.append(f"workload={holder['workload']}")
    if holder.get("phase"):
        parts.append(f"phase={holder['phase']}")

    eta_source = holder.get("eta_source")
    eta_s = holder.get("eta_s")
    overrun_s = holder.get("eta_overrun_s")
    exp_fin_at = holder.get("expected_finish_at")
    if eta_source == "expected_finish":
        if exp_fin_at:
            parts.append(f"expected_finish={exp_fin_at}")
        if isinstance(eta_s, (int, float)) and eta_s > 0:
            parts.append(f"eta={eta_s:g}s")
        else:
            ov = overrun_s if isinstance(overrun_s, (int, float)) else 0.0
            parts.append(f"overrun={ov:g}s")
    elif isinstance(eta_s, (int, float)):
        parts.append(f"eta={eta_s:g}s")

    expires_at = holder.get("expires_at")
    if expires_at:
        parts.append(f"expires={expires_at}")

    compact_detail = ", ".join(parts)

    next_action: str | None = None
    if eta_source == "expected_finish":
        if isinstance(eta_s, (int, float)) and eta_s > 0:
            fin_label = exp_fin_at or "expected finish"
            next_action = f"park until {fin_label} (~{eta_s:g}s remaining) before retrying instead of polling"
        else:
            ov = overrun_s if isinstance(overrun_s, (int, float)) else 0.0
            next_action = f"holder is {ov:g}s past expected finish; check `phonelab lock status` before retrying"
    elif expires_at:
        exp_in = holder.get("expires_in_s")
        rem_note = f" (~{exp_in:g}s remaining)" if isinstance(exp_in, (int, float)) else ""
        next_action = f"park until lease release or expiry at {expires_at}{rem_note}"

    return (compact_detail, next_action)


def _lock_wait_error(
    base_msg: str,
    *,
    reason: str,
    holder: Mapping[str, Any] | None,
    waited_ms: int | None = None,
    fallback_msg: str | None = None,
    fallback_next_action: str | None = None,
) -> LockError:
    detail, next_action = _format_holder_wait_detail(holder)
    msg = f"{base_msg} ({detail})" if detail else (fallback_msg or base_msg)
    return LockError(
        msg,
        reason=reason,
        retryable=True,
        next_action=next_action or fallback_next_action,
        holder=holder,
        waited_ms=waited_ms,
    )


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
            "detected_by_host": _local_host_id(),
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
    pool_host: str | None = None,
    local_host: str | None = None,
) -> dict[str, Any]:
    """Inspect lock state for `device` as data (never fails solely because a device is busy)."""
    key = _sanitize_key(device)
    resolved = resolve_lock_dir(lock_dir)
    meta_path, mutex_path, exec_path, quarantine_path = _paths_for(resolved, key)
    _token_path, gen_path, _uiauto_path = _aux_paths_for(resolved, key)
    reconcile_path = _reconcile_path_for(resolved, key)
    eff_local = (local_host or _local_host_id()).strip()

    if not resolved.exists():
        pool_conflict = bool(
            pool_host
            and pool_host.strip()
            and not _authority_host_matches(pool_host, local_host=local_host, allow_local_alias=True)
        )
        return {
            "device": key,
            "lock_dir": str(resolved),
            "locked": False,
            "busy": False,
            "contended": False,
            "expired": False,
            "quarantined": False,
            "quarantine_reason": None,
            "generation": 0,
            "heartbeat_age_s": None,
            "authority_host": pool_host.strip() if pool_host and pool_host.strip() else None,
            "authority_conflict": pool_conflict,
            "stale_holder": None,
            "unresolved_journal": False,
            "unresolved_journals": [],
            "wait_restore": False,
            "handoff_code": None,
            "lock": None,
            "holder": None,
            "quarantine": None,
            "last_reconciliation": None,
        }

    _ensure_lock_dir(resolved)
    contended = _is_exec_lock_held(exec_path)
    with _mutex(mutex_path):
        now = time.time()
        quarantine = _read_json_nofollow(quarantine_path)
        lock_data = _read_json_nofollow(meta_path)
        generation = _read_current_generation(gen_path, lock_data)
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
                try:
                    _assert_not_symlink(_token_path)
                    _token_path.unlink(missing_ok=True)
                except LockError:
                    pass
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

        heartbeat_age_s: float | None = None
        authority_host: str | None = pool_host.strip() if pool_host and pool_host.strip() else None
        if lock_data is not None:
            hb_epoch = (
                _parse_epoch(lock_data.get("heartbeat_at_epoch"))
                or _parse_epoch(lock_data.get("heartbeat_at"))
                or _parse_epoch(lock_data.get("acquired_at_epoch"))
                or _parse_epoch(lock_data.get("acquired_at"))
            )
            if hb_epoch is not None:
                heartbeat_age_s = round(max(0.0, now - hb_epoch), 3)
            raw_auth = lock_data.get("authority_host") or lock_data.get("host")
            if isinstance(raw_auth, str) and raw_auth.strip():
                authority_host = raw_auth.strip()

        authority_conflict = False
        if (
            pool_host
            and pool_host.strip()
            and not _authority_host_matches(pool_host, local_host=local_host, allow_local_alias=True)
        ):
            authority_conflict = True
        if lock_data is not None and not _record_authority_matches(
            lock_data, lock_root=resolved, local_host=local_host
        ):
            authority_conflict = True

        from .journal import list_unresolved_journals

        unresolved_journals = list_unresolved_journals(resolved, key)
        has_unresolved = bool(unresolved_journals)
        wait_restore = any(j.get("status") == "wait_restore" for j in unresolved_journals)
        handoff_code = WAIT_RESTORE if wait_restore else None

        return {
            "device": key,
            "lock_dir": str(resolved),
            "locked": live,
            "busy": bool(live or quarantined or contended or has_unresolved),
            "contended": contended,
            "expired": expired,
            "quarantined": quarantined,
            "quarantine_reason": q_reason,
            "generation": generation,
            "heartbeat_age_s": heartbeat_age_s,
            "authority_host": authority_host,
            "authority_conflict": authority_conflict,
            "stale_holder": stale_holder,
            "unresolved_journal": has_unresolved,
            "unresolved_journals": unresolved_journals,
            "wait_restore": wait_restore,
            "handoff_code": handoff_code,
            "lock": sanitized_lock,
            "holder": _build_holder_wait_metadata(lock_data, now=now) if live else None,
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
    track_pid: bool = True,
    host: str | None = None,
    authority_host: str | None = None,
    pool_host: str | None = None,
    process_start_token: str | None = None,
    workload: str | None = None,
    stage: str | None = None,
    eta_s: float | None = None,
    expected_finish_at: str | None = None,
    expected_finish_epoch: float | None = None,
    phase: str = "idle",
    mode: str = "persistent",
    session: bool = False,
    adb: Any = None,
    pool_config: Any = None,
    journal_role: str | None = None,
    require_credentials: bool = False,
    token: str | None = None,
    generation: int | None = None,
    managed_pgid: int | None = None,
    pgid: int | None = None,
    env: Mapping[str, str] | None = None,
    fs_type_probe: Callable[[Path], str | None] | None = None,
    token_probe: Callable[[int], str | None] | None = None,
    value_reader: Callable[..., Any] | None = None,
    value_writer: Callable[..., Any] | None = None,
    identity_probe: Callable[..., Any] | None = None,
    process_stopper: Callable[..., Any] | None = None,
    file_remover: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Acquire or refresh a lease.

    A new lease tracks `pid`, else this process. `track_pid=False` without `pid` records `pid: null`: the lease
    then lasts until release or TTL expiry. A refresh keeps the existing holder unless `pid` is given.
    """
    from .journal import (
        SESSION_TTL_GUIDANCE,
        list_journal_paths,
        open_session_journal,
        recover_device_journals,
        resolve_device_role,
    )

    if not owner or not owner.strip():
        raise LockError("lock owner must be non-empty", reason="invalid_owner")
    eff_ttl = float(ttl_seconds) if ttl_seconds is not None else float(ttl_s)
    if eff_ttl <= 0:
        raise LockError("lock ttl_s must be positive", reason="invalid_ttl")
    _resolve_expected_finish_epoch(
        now=time.time(),
        eta_s=eta_s,
        expected_finish_epoch=expected_finish_epoch,
        expected_finish_at=expected_finish_at,
    )
    norm_stage = _normalize_stage(stage)

    eff_mode = "session" if session else mode
    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    validate_authority(resolved, pool_host=pool_host, env=env, fs_type_probe=fs_type_probe)

    eff_role = journal_role
    if session or pool_config is not None or journal_role is not None:
        if eff_role is None:
            eff_role = resolve_device_role(
                device_key=key,
                serial=getattr(adb, "serial", None) if adb is not None else None,
                pool_config=pool_config,
            )
        elif eff_role not in ("lab", "personal"):
            raise LockError(
                f"unknown device role {eff_role!r}; failing closed",
                reason="unknown_role",
                retryable=False,
                exit_code=3,
            )

    meta_path, mutex_path, _exec_path, quarantine_path = _paths_for(resolved, key)
    token_path, gen_path, _uiauto_path = _aux_paths_for(resolved, key)
    env_tok, env_gen, _env_owner, _env_pgid = _read_env_credentials(key, env)
    eff_tok = token if token is not None else env_tok
    eff_gen = generation if generation is not None else env_gen

    # D9: Check unresolved journals before admitting new work (skip only for same-owner refresh of live session).
    needs_recovery_check = False
    with _mutex(mutex_path):
        now_pre = time.time()
        existing_pre = _read_json_nofollow(meta_path)
        same_live_session = bool(
            existing_pre is not None
            and _is_live_lock(existing_pre, now=now_pre)
            and existing_pre.get("owner") == owner
            and existing_pre.get("mode") == "session"
        )
        # A live lease still owns its journals; a refused caller must never finalize them.
        live_holder = bool(
            existing_pre is not None
            and not force
            and _detect_stale_reason(existing_pre, now=now_pre, token_probe=token_probe) is None
        )
        if not same_live_session and not live_holder and list_journal_paths(resolved, key):
            needs_recovery_check = True
    if needs_recovery_check:
        recover_device_journals(
            key,
            lock_dir=resolved,
            adb=adb,
            role=eff_role,
            pool_config=pool_config,
            value_reader=value_reader,
            value_writer=value_writer,
            process_stopper=process_stopper,
            file_remover=file_remover,
            identity_probe=identity_probe,
        )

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
                _assert_not_symlink(token_path)
                token_path.unlink(missing_ok=True)
                raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")

        if _is_active_quarantine(quarantine, now=now):
            raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")

        if existing is not None:
            if not force:
                check_authority_host(pool_host=pool_host, existing_lock=existing, lock_root=resolved)
            if existing.get("owner") != owner and not force:
                holder = _build_holder_wait_metadata(existing, now=now)
                raise _lock_wait_error(
                    f"device {key} is locked",
                    reason="locked",
                    holder=holder,
                    fallback_msg=f"device {key} is locked by {existing.get('owner')!r} until {existing.get('expires_at')}",
                )
            if existing.get("owner") == owner:
                _verify_lease_credentials(
                    key,
                    existing,
                    owner=owner,
                    token=eff_tok,
                    generation=eff_gen,
                    require_credentials=bool(require_credentials or existing.get("require_credentials")),
                )
                prev_seq = existing.get("heartbeat_seq")
                next_seq = (int(prev_seq) + 1) if isinstance(prev_seq, int) and not isinstance(prev_seq, bool) else 1
                stored_gen = existing.get("generation")
                if not isinstance(stored_gen, int) or isinstance(stored_gen, bool):
                    stored_gen = _next_generation(gen_path, existing)
                stored_digest = existing.get("token_sha256")
                raw_token = _read_private_text(token_path)
                if not stored_digest:
                    raw_token = secrets.token_hex(32)
                    stored_digest = _token_digest(raw_token)
                    _write_private_text_atomic(token_path, raw_token + "\n")
                fin_ep = _resolve_expected_finish_epoch(
                    now=now,
                    eta_s=eta_s,
                    expected_finish_epoch=expected_finish_epoch,
                    expected_finish_at=expected_finish_at,
                )
                if fin_ep is None:
                    fin_ep = _first_parsed_epoch(existing, "expected_finish_epoch", "expected_finish_at")
                eff_stage = norm_stage if norm_stage is not None else _normalize_stage(existing.get("stage"))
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
                    authority_host=(
                        authority_host
                        if authority_host is not None
                        else existing.get("authority_host")
                    ),
                    process_start_token=(
                        process_start_token
                        if process_start_token is not None
                        else existing.get("process_start_token")
                    ),
                    workload=workload if workload is not None else existing.get("workload"),
                    stage=eff_stage,
                    expected_finish_epoch=fin_ep,
                    phase=phase if phase != "idle" else str(existing.get("phase") or "idle"),
                    mode=str(existing.get("mode") or eff_mode),
                    require_credentials=bool(existing.get("require_credentials") or require_credentials),
                    generation=stored_gen,
                    token_sha256=str(stored_digest),
                    managed_pgid=managed_pgid if managed_pgid is not None else existing.get("managed_pgid"),
                    pgid=pgid if pgid is not None else existing.get("pgid"),
                    lease_id=existing.get("lease_id"),
                    note=existing.get("note"),
                    token_probe=token_probe,
                    host_fingerprint=(
                        existing.get("host_fingerprint")
                        if host is None and authority_host is None
                        else _fingerprint_for(host, authority_host)
                    ),
                )
                if existing.get("session_journal_id"):
                    payload["session_journal_id"] = existing["session_journal_id"]
                _write_json_atomic(meta_path, payload)
                ret = dict(payload)
                if raw_token:
                    ret["lease_token"] = raw_token
                ret["token_file"] = str(token_path)
                if existing.get("mode") == "session" or session:
                    ret["session_ttl_guidance"] = SESSION_TTL_GUIDANCE
                return ret

        eff_authority = authority_host if authority_host is not None else (host if host is not None else _local_host_id())
        new_gen = _next_generation(gen_path, existing)
        new_token = secrets.token_hex(32)
        new_digest = _token_digest(new_token)
        _write_private_text_atomic(token_path, new_token + "\n")
        fin_ep = _resolve_expected_finish_epoch(
            now=now,
            eta_s=eta_s,
            expected_finish_epoch=expected_finish_epoch,
            expected_finish_at=expected_finish_at,
        )
        payload = _build_lock_payload(
            key,
            owner,
            eff_ttl,
            now=now,
            command=command,
            heartbeat_seq=0,
            pid=pid if pid is not None else (os.getpid() if track_pid else None),
            host=host,
            authority_host=eff_authority,
            process_start_token=process_start_token,
            workload=workload,
            stage=norm_stage,
            expected_finish_epoch=fin_ep,
            phase=phase,
            mode=eff_mode,
            require_credentials=require_credentials,
            generation=new_gen,
            token_sha256=new_digest,
            managed_pgid=managed_pgid,
            pgid=pgid,
            token_probe=token_probe,
            host_fingerprint=_fingerprint_for(host, eff_authority),
        )
        if session:
            journal = open_session_journal(
                key,
                owner=owner,
                generation=new_gen,
                mode="session",
                lock_dir=resolved,
                adb=adb,
                role=eff_role,
                authority_host=eff_authority,
            )
            payload["session_journal_id"] = journal["journal_id"]
        _write_json_atomic(meta_path, payload)
        ret = dict(payload)
        ret["lease_token"] = new_token
        ret["token_file"] = str(token_path)
        if session:
            ret["session_ttl_guidance"] = SESSION_TTL_GUIDANCE
        return ret


def acquire_lock_with_wait(
    device: str,
    *,
    owner: str,
    wait_timeout_s: float = 0.0,
    **acquire_kwargs: Any,
) -> dict[str, Any]:
    """`acquire_lock`, polling up to `wait_timeout_s` while another live lease holds the device.

    Only `locked` contention is retried; quarantine, authority, and credential errors surface at once.
    """
    from .registry import note_lease_wait_ms

    wait_s = float(wait_timeout_s)
    if not math.isfinite(wait_s) or wait_s < 0:
        raise LockError(
            "wait_timeout_s must be finite and non-negative", reason="invalid_timeout", retryable=False, exit_code=2
        )
    t0 = time.monotonic()
    delay = 0.05
    try:
        while True:
            try:
                return acquire_lock(device, owner=owner, **acquire_kwargs)
            except LockError as exc:
                if exc.reason != "locked" or wait_s == 0:
                    raise
                remaining = t0 + wait_s - time.monotonic()
                if remaining <= 0:
                    waited_ms = max(0, int((time.monotonic() - t0) * 1000))
                    key = _sanitize_key(device)
                    resolved_dir = resolve_lock_dir(acquire_kwargs.get("lock_dir"))
                    meta_path, mutex_path, _exec_path, _quarantine_path = _paths_for(resolved_dir, key)
                    holder = _read_live_holder_metadata(meta_path, mutex_path) or exc.holder
                    raise _lock_wait_error(
                        f"timed out after {wait_s:g}s waiting for device {key}",
                        reason="timeout",
                        holder=holder,
                        waited_ms=waited_ms,
                        fallback_msg=f"timed out after {wait_s:g}s: {exc}",
                        fallback_next_action=exc.next_action,
                    ) from None
            time.sleep(min(remaining, delay * random.uniform(0.8, 1.2)))
            delay = min(ACQUIRE_POLL_MAX_S, delay * 1.5)
    finally:
        note_lease_wait_ms(int((time.monotonic() - t0) * 1000))


def renew_lock(
    device: str,
    *,
    owner: str | None = None,
    ttl_s: float = DEFAULT_TTL_S,
    ttl_seconds: float | None = None,
    lock_dir: str | Path | None = None,
    workload: str | None = None,
    stage: str | None = None,
    eta_s: float | None = None,
    expected_finish_at: str | None = None,
    expected_finish_epoch: float | None = None,
    clear_eta: bool = False,
    phase: str | None = None,
    managed_pgid: int | None = None,
    token: str | None = None,
    generation: int | None = None,
    pool_host: str | None = None,
    env: Mapping[str, str] | None = None,
    fs_type_probe: Callable[[Path], str | None] | None = None,
    token_probe: Callable[[int], str | None] | None = None,
) -> dict[str, Any]:
    """Update heartbeat metadata, increment `heartbeat_seq`, and extend `expires_at` on a live lock."""
    eff_ttl = float(ttl_seconds) if ttl_seconds is not None else float(ttl_s)
    if eff_ttl <= 0:
        raise LockError("lock ttl_s must be positive", reason="invalid_ttl")
    if phase is not None and phase not in VALID_LEASE_PHASES:
        raise LockError(f"invalid lease phase {phase!r}; expected idle, ui, or compute", reason="invalid_phase")
    _resolve_expected_finish_epoch(
        now=time.time(),
        eta_s=eta_s,
        expected_finish_epoch=expected_finish_epoch,
        expected_finish_at=expected_finish_at,
    )
    norm_stage = _normalize_stage(stage)

    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    validate_authority(resolved, pool_host=pool_host, env=env, fs_type_probe=fs_type_probe)

    meta_path, mutex_path, _exec_path, quarantine_path = _paths_for(resolved, key)
    token_path, _gen_path, _uiauto_path = _aux_paths_for(resolved, key)
    env_tok, env_gen, _env_owner, _env_pgid = _read_env_credentials(key, env)
    eff_tok = token if token is not None else env_tok
    eff_gen = generation if generation is not None else env_gen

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
            _assert_not_symlink(token_path)
            token_path.unlink(missing_ok=True)
            raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")

        check_authority_host(pool_host=pool_host, existing_lock=existing, lock_root=resolved)
        _verify_lease_credentials(key, existing, owner=owner, token=eff_tok, generation=eff_gen)
        eff_owner = owner if owner is not None else str(existing.get("owner") or "")
        prev_seq = existing.get("heartbeat_seq")
        next_seq = (int(prev_seq) + 1) if isinstance(prev_seq, int) and not isinstance(prev_seq, bool) else 1
        existing_pid = existing.get("pid")
        fin_ep = _resolve_expected_finish_epoch(
            now=now,
            eta_s=eta_s,
            expected_finish_epoch=expected_finish_epoch,
            expected_finish_at=expected_finish_at,
        )
        if fin_ep is None and not clear_eta:
            fin_ep = _first_parsed_epoch(existing, "expected_finish_epoch", "expected_finish_at")
        eff_stage = norm_stage if norm_stage is not None else _normalize_stage(existing.get("stage"))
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
            authority_host=(
                existing.get("authority_host") if isinstance(existing.get("authority_host"), str) else None
            ),
            process_start_token=(
                existing.get("process_start_token")
                if isinstance(existing.get("process_start_token"), str)
                else None
            ),
            workload=workload if workload is not None else existing.get("workload"),
            stage=eff_stage,
            expected_finish_epoch=fin_ep,
            phase=phase if phase is not None else str(existing.get("phase") or "idle"),
            mode=str(existing.get("mode") or "persistent"),
            require_credentials=bool(existing.get("require_credentials")),
            generation=existing.get("generation"),
            token_sha256=(
                existing.get("token_sha256") if isinstance(existing.get("token_sha256"), str) else None
            ),
            managed_pgid=managed_pgid if managed_pgid is not None else existing.get("managed_pgid"),
            pgid=existing.get("pgid"),
            lease_id=existing.get("lease_id"),
            note=existing.get("note"),
            token_probe=token_probe,
            host_fingerprint=existing.get("host_fingerprint"),
        )
        if existing.get("session_journal_id"):
            payload["session_journal_id"] = existing["session_journal_id"]
        _write_json_atomic(meta_path, payload)
        return payload


def release_lock(
    device: str,
    *,
    owner: str | None = None,
    lock_dir: str | Path | None = None,
    force: bool = False,
    token: str | None = None,
    generation: int | None = None,
    env: Mapping[str, str] | None = None,
    adb: Any = None,
    value_reader: Callable[..., Any] | None = None,
    value_writer: Callable[..., Any] | None = None,
    process_stopper: Callable[..., Any] | None = None,
    file_remover: Callable[..., Any] | None = None,
    identity_probe: Callable[..., Any] | None = None,
    is_safe_inactive: Callable[[], bool] | None = None,
    drain_timeout_s: float = 5.0,
    finalize_journal_on_release: bool = True,
) -> dict[str, Any]:
    """Release `device`'s lock file and finalize any bound session journals.

    If journal finalization is incomplete or uncertain, retains the journal and raises
    `OwnerHandoff(WAIT_RESTORE)` (exit 20) — NEVER returns success.
    """
    from .journal import finalize_journal, list_journal_paths

    key = _sanitize_key(device)
    resolved = resolve_lock_dir(lock_dir)
    meta_path, mutex_path, _exec_path, _quarantine_path = _paths_for(resolved, key)
    token_path, _gen_path, _uiauto_path = _aux_paths_for(resolved, key)
    if not resolved.exists():
        return {"released": False, "device": key, "reason": "not_locked"}

    env_tok, env_gen, _env_owner, _env_pgid = _read_env_credentials(key, env)
    eff_tok = token if token is not None else env_tok
    eff_gen = generation if generation is not None else env_gen

    _ensure_lock_dir(resolved)
    with _mutex(mutex_path):
        now = time.time()
        existing = _read_json_nofollow(meta_path)
        pending_journals = list_journal_paths(resolved, key) if finalize_journal_on_release else []
        if existing is None and not pending_journals:
            return {"released": False, "device": key, "reason": "not_locked"}
        if existing is not None:
            _validate_lock_payload(existing, meta_path)
            if not force and _is_live_lock(existing, now=now):
                _verify_lease_credentials(key, existing, owner=owner, token=eff_tok, generation=eff_gen)
            elif not force and (eff_tok is not None or eff_gen is not None):
                _verify_lease_credentials(key, existing, owner=owner, token=eff_tok, generation=eff_gen)

    # Finalize unresolved journals outside the metadata mutex (finalize_journal acquires mutex internally).
    # `--force` overrides owner mismatch, NEVER bypasses D8/D9 journal recovery.
    journal_summaries: list[dict[str, Any]] = []
    if pending_journals:
        for _jpath, jdata in pending_journals:
            jid = str(jdata.get("journal_id") or "")
            summary = finalize_journal(
                key,
                lock_dir=resolved,
                journal_id=jid or None,
                adb=adb,
                recovery_mode=existing is None,
                drain_timeout_s=drain_timeout_s,
                require_confirmed_identity=True,
                value_reader=value_reader,
                value_writer=value_writer,
                process_stopper=process_stopper,
                file_remover=file_remover,
                identity_probe=identity_probe,
                is_safe_inactive=is_safe_inactive,
            )
            journal_summaries.append(summary)

    with _mutex(mutex_path):
        existing_after = _read_json_nofollow(meta_path)
        if existing_after is None:
            return {
                "released": bool(journal_summaries),
                "device": key,
                "reason": "journals_finalized" if journal_summaries else "not_locked",
                "journal_summaries": journal_summaries,
            }
        _assert_not_symlink(meta_path)
        meta_path.unlink(missing_ok=True)
        _assert_not_symlink(token_path)
        token_path.unlink(missing_ok=True)
        out: dict[str, Any] = {
            "released": True,
            "device": key,
            "owner": existing_after.get("owner"),
            "generation": existing_after.get("generation"),
        }
        if journal_summaries:
            out["journal_summaries"] = journal_summaries
        return out


def transition_lease_phase(
    device: str,
    *,
    phase: str,
    owner: str | None = None,
    token: str | None = None,
    generation: int | None = None,
    lock_dir: str | Path | None = None,
    ttl_s: float | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Transition an exclusively owned live lease across `idle`, `ui`, and `compute` phases."""
    if phase not in VALID_LEASE_PHASES:
        raise LockError(f"invalid lease phase {phase!r}; expected idle, ui, or compute", reason="invalid_phase")
    eff_ttl = float(ttl_s) if ttl_s is not None else DEFAULT_SHORT_LEASE_TTL_S
    return renew_lock(
        device,
        owner=owner,
        ttl_s=eff_ttl,
        lock_dir=lock_dir,
        phase=phase,
        token=token,
        generation=generation,
        env=env,
    )


@contextmanager
def uiautomation_guard(
    device_or_adb: Any,
    *,
    lock_dir: str | Path | None = None,
    wait_timeout_s: float = DEFAULT_WAIT_TIMEOUT_S,
    cancel_event: threading.Event | None = None,
) -> Iterator[int]:
    """Serialize UiAutomation access per device even within an already-held exclusive lease."""
    key = device_lock_key(device_or_adb)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    _token_path, _gen_path, uiauto_path = _aux_paths_for(resolved, key)
    fd = _open_nofollow_rw(uiauto_path)
    try:
        wait_ms = _acquire_flock_with_deadline(
            fd,
            fcntl.LOCK_EX,
            wait_timeout_s=wait_timeout_s,
            cancel_event=cancel_event,
        )
        yield wait_ms
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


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
    pool_config: Any = None,
    local_host: str | None = None,
    value_reader: Callable[..., Any] | None = None,
    value_writer: Callable[..., Any] | None = None,
    process_stopper: Callable[..., Any] | None = None,
    file_remover: Callable[..., Any] | None = None,
    identity_probe: Callable[..., Any] | None = None,
    is_safe_inactive: Callable[[], bool] | None = None,
    drain_timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Explicitly reconcile host+device state and clear dirty-device quarantine for the next clean `acquire`.

    D8/D9: Always checks and recovers retained session journals BEFORE clearing expired
    persistent leases or quarantine. Never bypasses `WAIT_RESTORE`.
    """
    from .journal import list_journal_paths, recover_device_journals

    if not owner or not owner.strip():
        raise LockError("reconcile owner must be non-empty", reason="invalid_owner")
    if not reason or not reason.strip():
        raise LockError("reconcile reason must be non-empty", reason="invalid_reason")

    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    meta_path, mutex_path, exec_path, quarantine_path = _paths_for(resolved, key)
    reconcile_path = _reconcile_path_for(resolved, key)

    # Check exclusive authority first and recover retained journals BEFORE clearing stale leases or quarantine.
    exec_fd = _open_nofollow_rw(exec_path)
    try:
        try:
            fcntl.flock(exec_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LockError(
                f"device {key} still has an active guarded process holding execution lock",
                reason="active_holder",
            ) from None

        # Pre-check active live lock (do not finalize journals belonging to a live non-stale holder).
        with _mutex(mutex_path):
            now_pre = time.time()
            existing_pre = _read_json_nofollow(meta_path)
            if existing_pre is not None:
                _validate_lock_payload(existing_pre, meta_path)
                stale_pre = _detect_stale_reason(existing_pre, now=now_pre, token_probe=token_probe)
                if stale_pre is None:
                    raise LockError(
                        f"device {key} has an active live lock held by {existing_pre.get('owner')!r}",
                        reason="active_holder",
                    )
            has_journals = bool(list_journal_paths(resolved, key))

        journal_summaries: list[dict[str, Any]] = []
        if has_journals:
            journal_summaries = recover_device_journals(
                key,
                lock_dir=resolved,
                adb=adb,
                pool_config=pool_config,
                local_host=local_host,
                value_reader=value_reader,
                value_writer=value_writer,
                process_stopper=process_stopper,
                file_remover=file_remover,
                identity_probe=identity_probe,
                is_safe_inactive=is_safe_inactive,
                drain_timeout_s=drain_timeout_s,
            )

        with _mutex(mutex_path):
            now = time.time()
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
                    _is_local_holder(stale_holder)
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

            reconcile_record: dict[str, Any] = {
                "schema": RECONCILE_SCHEMA,
                "device": key,
                "reconciled": True,
                "was_quarantined": was_quarantined,
                "owner": owner.strip(),
                "reason": redact_text(reason.strip()),
                "reconciled_at": _iso_utc(now),
                "reconciled_at_epoch": now,
                "host": _local_host_id(),
                "pid": os.getpid(),
                "cleared_quarantine_reason": redact_text(cleared_reason) if cleared_reason else None,
                "stale_holder": _sanitize_lock_record(stale_holder),
                "device_probe": _sanitize_lock_record(probe_result) or probe_result,
            }
            if journal_summaries:
                reconcile_record["journal_summaries"] = journal_summaries
            _write_json_atomic(reconcile_path, reconcile_record)
            _assert_not_symlink(quarantine_path)
            quarantine_path.unlink(missing_ok=True)
            return reconcile_record
    finally:
        try:
            fcntl.flock(exec_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(exec_fd)


def _busy_process_rows(adb: Any, patterns: Sequence[str]) -> list[tuple[str, list[str]]]:
    """Return `(pattern, ps columns)` for every `ps -A` row matching a busy pattern."""
    if not patterns:
        return []
    output = adb.shell("ps", "-A")
    if not output:
        return []
    matched: list[tuple[str, list[str]]] = []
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
            if pat_low in haystack:
                matched.append((pat, cols))
    return matched


def check_busy_processes(
    adb: Any,
    patterns: Sequence[str] = DEFAULT_BUSY_PROCESSES,
) -> list[str]:
    """Return any busy process patterns currently running on the device (`ps -A`)."""
    return list(dict.fromkeys(pat for pat, _cols in _busy_process_rows(adb, patterns)))


def _is_idle_background_app(adb: Any, cols: Sequence[str]) -> bool:
    """True only when a `ps -A` row is provably a non-running app in the background; unknown means False."""
    # Frozen cached apps report `D` on newer kernels, so accept it alongside `S` and `T`.
    if len(cols) < 4 or not cols[1].isdigit() or cols[-2] not in ("S", "D", "T"):
        return False
    try:
        adj = int(adb.shell("cat", f"/proc/{cols[1]}/oom_score_adj").strip())
    except (AdbError, ValueError):
        return False
    return any(adj in band for band in _IDLE_APP_ADJ_BANDS)


def _pgid_is_alive(pgid: int) -> bool:
    if pgid <= 1:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        return exc.errno == errno.EPERM


def _terminate_and_confirm_quiescence(
    proc: subprocess.Popen[Any],
    pgid: int,
    *,
    grace_s: float = DEFAULT_KILL_GRACE_S,
    kill_timeout_s: float | None = None,
) -> bool:
    """Terminate verified managed child group (`SIGTERM` -> grace -> `SIGKILL`) and confirm quiescence."""
    safe_pgid = pgid > 1 and pgid != os.getpgrp()
    eff_grace = max(0.05, float(grace_s))
    eff_kill_wait = max(1.0, float(kill_timeout_s) if kill_timeout_s is not None else eff_grace)

    if safe_pgid and _pgid_is_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            pass
    elif proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass

    deadline = time.monotonic() + eff_grace
    while time.monotonic() < deadline:
        proc.poll()
        group_gone = (not _pgid_is_alive(pgid)) if safe_pgid else (proc.returncode is not None)
        if proc.returncode is not None and group_gone:
            return True
        time.sleep(0.02)

    if safe_pgid and _pgid_is_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            pass
    elif proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass

    kill_deadline = time.monotonic() + eff_kill_wait
    while time.monotonic() < kill_deadline:
        proc.poll()
        group_gone = (not _pgid_is_alive(pgid)) if safe_pgid else (proc.returncode is not None)
        if proc.returncode is not None and group_gone:
            return True
        time.sleep(0.02)

    try:
        proc.wait(timeout=0.2)
    except subprocess.TimeoutExpired:
        pass
    return proc.returncode is not None and ((not _pgid_is_alive(pgid)) if safe_pgid else True)


def _stream_has_fileno(stream: Any) -> bool:
    if stream is None or isinstance(stream, int):
        return False
    fn = getattr(stream, "fileno", None)
    if not callable(fn):
        return False
    try:
        fn()
        return True
    except (io.UnsupportedOperation, OSError, ValueError):
        return False


def _persist_quarantine_direct(
    *,
    key: str,
    meta_path: Path,
    token_path: Path,
    quarantine_path: Path,
    reason: str,
    holder: Mapping[str, Any] | None,
    managed_pgid: int | None = None,
) -> dict[str, Any]:
    now = time.time()
    q_payload: dict[str, Any] = {
        "schema": QUARANTINE_SCHEMA,
        "device": key,
        "quarantined": True,
        "reason": reason,
        "quarantine_reason": reason,
        "quarantined_at": _iso_utc(now),
        "quarantined_at_epoch": now,
        "detected_by_host": _local_host_id(),
        "detected_by_pid": os.getpid(),
        "stale_holder": _sanitize_lock_record(dict(holder)) if holder else {},
    }
    if managed_pgid is not None:
        q_payload["managed_pgid"] = int(managed_pgid)
    _write_json_atomic(quarantine_path, _sanitize_lock_record(q_payload) or q_payload)
    _assert_not_symlink(meta_path)
    meta_path.unlink(missing_ok=True)
    _assert_not_symlink(token_path)
    token_path.unlink(missing_ok=True)
    return q_payload


def run_under_lock(
    device: str,
    command: Sequence[str],
    *,
    owner: str | None = None,
    lock_dir: str | Path | None = None,
    ttl_s: float = DEFAULT_SHORT_LEASE_TTL_S,
    wait_timeout_s: float = DEFAULT_WAIT_TIMEOUT_S,
    heartbeat_interval_s: float | None = None,
    grace_s: float = DEFAULT_KILL_GRACE_S,
    workload: str | None = None,
    stage: str | None = None,
    eta_s: float | None = None,
    expected_finish_at: str | None = None,
    expected_finish_epoch: float | None = None,
    phase: str = "compute",
    pool_host: str | None = None,
    env: Mapping[str, str] | None = None,
    stdout: Any = None,
    stderr: Any = None,
    fs_type_probe: Callable[[Path], str | None] | None = None,
    cancel_event: threading.Event | None = None,
    install_signal_handlers: bool = True,
    require_lab_role: bool = False,
    pool_config: Any = None,
    device_selector: str | None = None,
    device_serial: str | None = None,
    kill_timeout_s: float | None = None,
    adb: Any = None,
    journal_role: str | None = None,
    value_reader: Callable[..., Any] | None = None,
    value_writer: Callable[..., Any] | None = None,
    process_stopper: Callable[..., Any] | None = None,
    file_remover: Callable[..., Any] | None = None,
    identity_probe: Callable[..., Any] | None = None,
    is_safe_inactive: Callable[[], bool] | None = None,
    drain_timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Run `command` under an exclusive single-host lease with heartbeats, cancellation, quiescence, and D8 journal."""
    from .journal import (
        finalize_journal,
        get_active_journal,
        list_journal_paths,
        open_session_journal,
        recover_device_journals,
        resolve_device_role,
    )

    cmd_list = [str(part) for part in command]
    if not cmd_list:
        raise LockError("lock run requires a command after --", reason="invalid_command", exit_code=2)
    if float(ttl_s) <= 0:
        raise LockError("lock ttl_s must be positive", reason="invalid_ttl")
    if float(wait_timeout_s) < 0:
        raise LockError("wait_timeout_s must be non-negative", reason="invalid_timeout")
    if phase not in VALID_LEASE_PHASES:
        raise LockError(f"invalid lease phase {phase!r}", reason="invalid_phase")
    _resolve_expected_finish_epoch(
        now=time.time(),
        eta_s=eta_s,
        expected_finish_epoch=expected_finish_epoch,
        expected_finish_at=expected_finish_at,
    )
    norm_stage = _normalize_stage(stage)

    key = _sanitize_key(device)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    validate_authority(resolved, pool_host=pool_host, env=env, fs_type_probe=fs_type_probe)

    if require_lab_role:
        from .devices import assert_lab_role_for_exec

        try:
            assert_lab_role_for_exec(
                device_key=key,
                query=device_selector,
                serial=device_serial,
                pool_config=pool_config,
            )
        except AdbError as exc:
            msg = str(exc)
            reason = "ambiguous_selector" if "ambiguous" in msg.casefold() else "role_forbidden"
            exit_c = 2 if reason == "ambiguous_selector" else 3
            raise LockError(
                msg,
                reason=reason,
                retryable=False,
                next_action="configure explicit role='lab' in pool.json for dedicated lab devices, "
                "or use policy-checked phonelab commands",
                exit_code=exit_c,
            ) from None

    eff_owner = owner or f"phonelab-{os.getpid()}"
    eff_hb = (
        float(heartbeat_interval_s)
        if heartbeat_interval_s is not None
        else max(0.05, min(float(ttl_s) / 3.0, 15.0))
    )
    meta_path, mutex_path, exec_path, quarantine_path = _paths_for(resolved, key)
    token_path, gen_path, _uiauto_path = _aux_paths_for(resolved, key)

    base_env = dict(os.environ if env is None else env)
    env_tok, env_gen, env_owner, _env_pgid = _read_env_credentials(key, base_env)

    stop_cancel = cancel_event if cancel_event is not None else threading.Event()
    received_signal: list[int] = []
    old_sigint = None
    old_sigterm = None
    signals_installed = False

    def _on_signal(signum: int, _frame: Any) -> None:
        received_signal.append(signum)
        stop_cancel.set()

    if install_signal_handlers and threading.current_thread() is threading.main_thread():
        old_sigint = signal.getsignal(signal.SIGINT)
        old_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGINT, _on_signal)
        signal.signal(signal.SIGTERM, _on_signal)
        signals_installed = True

    eff_role = journal_role
    if eff_role is None:
        if pool_config is not None or require_lab_role:
            eff_role = resolve_device_role(
                device_key=key,
                query=device_selector,
                serial=device_serial,
                pool_config=pool_config,
            )
        else:
            eff_role = "lab"
    elif eff_role not in ("lab", "personal"):
        raise LockError(f"unknown device role {eff_role!r}; failing closed", reason="unknown_role", exit_code=3)

    exec_fd: int | None = None
    acquired_fresh = False
    lease_token: str | None = None
    lease_gen: int | None = None
    lease_wait_ms = 0
    lease_wait_recorded = False
    heartbeat_count = 0
    heartbeat_lost = threading.Event()
    hb_stop = threading.Event()
    hb_thread: threading.Thread | None = None
    child_pgid: int | None = None
    proc: subprocess.Popen[Any] | None = None
    stdout_drain_thread: threading.Thread | None = None
    quiesced = True
    quarantined_out = False
    quarantine_reason_out: str | None = None
    exit_code = 1
    holder_snapshot: dict[str, Any] | None = None
    opened_journal_id: str | None = None
    opened_journal_mode: str | None = None
    journal_finalized = False
    handoff_out: dict[str, Any] | None = None

    try:
        t_wait_start = time.monotonic()
        wait_deadline = t_wait_start + float(wait_timeout_s)

        # Check for valid nested credential reuse OR matching persistent `--session` lease.
        nested = False
        outer_journal_id: str | None = None
        if env_tok and env_gen is not None:
            with _mutex(mutex_path):
                now = time.time()
                quarantine = _read_json_nofollow(quarantine_path)
                if _is_active_quarantine(quarantine, now=now):
                    raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")
                existing = _read_json_nofollow(meta_path)
                if existing is not None:
                    _validate_lock_payload(existing, meta_path)
                    if _record_is_nested_match(key, existing, owner=owner or env_owner, token=env_tok, generation=env_gen):
                        nested = True
                        lease_token = env_tok
                        lease_gen = env_gen
                        eff_owner = str(existing.get("owner") or eff_owner)
                        holder_snapshot = existing
                        outer_journal_id = existing.get("session_journal_id")
        elif owner:
            with _mutex(mutex_path):
                now = time.time()
                quarantine = _read_json_nofollow(quarantine_path)
                if not _is_active_quarantine(quarantine, now=now):
                    existing = _read_json_nofollow(meta_path)
                    if (
                        existing is not None
                        and _is_live_lock(existing, now=now)
                        and existing.get("mode") == "session"
                        and not existing.get("require_credentials")
                        and existing.get("owner") == owner
                    ):
                        nested = True
                        lease_token = _read_private_text(token_path) or None
                        lease_gen = existing.get("generation")
                        eff_owner = owner
                        holder_snapshot = existing
                        outer_journal_id = existing.get("session_journal_id")

        if nested:
            # Stack/join a child journal bound to the outer session lease generation.
            outer_j = get_active_journal(key, lock_dir=resolved, journal_id=outer_journal_id)
            if outer_j is not None and outer_j.get("status") == "open":
                if lease_gen is not None:
                    child_j = open_session_journal(
                        key,
                        owner=eff_owner,
                        generation=int(lease_gen),
                        mode="child",
                        lock_dir=resolved,
                        adb=adb,
                        role=str(outer_j.get("role") or eff_role),
                        parent_journal_id=str(outer_j.get("journal_id") or ""),
                    )
                    opened_journal_id = str(child_j["journal_id"])
                    opened_journal_mode = "child"

        if not nested:
            # D9: Check unresolved journals before admitting new work.
            if list_journal_paths(resolved, key):
                recover_device_journals(
                    key,
                    lock_dir=resolved,
                    adb=adb,
                    role=eff_role,
                    pool_config=pool_config,
                    value_reader=value_reader,
                    value_writer=value_writer,
                    process_stopper=process_stopper,
                    file_remover=file_remover,
                    identity_probe=identity_probe,
                    is_safe_inactive=is_safe_inactive,
                    drain_timeout_s=drain_timeout_s,
                )

            exec_fd = _open_nofollow_rw(exec_path)
            poll_delay = 0.02
            while True:
                remaining = max(0.0, wait_deadline - time.monotonic())
                try:
                    _acquire_flock_with_deadline(
                        exec_fd,
                        fcntl.LOCK_EX,
                        wait_timeout_s=remaining,
                        cancel_event=stop_cancel,
                    )
                except LockError as exc:
                    if exc.reason in ("timeout", "locked"):
                        waited_ms = max(0, int((time.monotonic() - t_wait_start) * 1000))
                        holder = _read_live_holder_metadata(meta_path, mutex_path)
                        base_msg = (
                            f"timed out waiting for exclusive device {key} lock"
                            if exc.reason == "timeout"
                            else f"device {key} has an exclusive execution lock"
                        )
                        raise _lock_wait_error(
                            base_msg,
                            reason=exc.reason,
                            holder=holder,
                            waited_ms=waited_ms,
                        ) from None
                    raise
                # Verify metadata under mutex; if a persistent lock (no flock) is held, wait & retry.
                retry_wait = False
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
                            _assert_not_symlink(token_path)
                            token_path.unlink(missing_ok=True)
                            raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")
                    if _is_active_quarantine(quarantine, now=now):
                        raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")
                    if existing is not None:
                        check_authority_host(pool_host=pool_host, existing_lock=existing, lock_root=resolved)
                        retry_wait = True
                    else:
                        new_gen = _next_generation(gen_path, existing)
                        new_tok = secrets.token_hex(32)
                        _write_private_text_atomic(token_path, new_tok + "\n")
                        jrec = open_session_journal(
                            key,
                            owner=eff_owner,
                            generation=new_gen,
                            mode="run",
                            lock_dir=resolved,
                            adb=adb,
                            role=eff_role,
                            authority_host=_local_host_id(),
                        )
                        opened_journal_id = str(jrec["journal_id"])
                        opened_journal_mode = "run"
                        fin_ep = _resolve_expected_finish_epoch(
                            now=now,
                            eta_s=eta_s,
                            expected_finish_epoch=expected_finish_epoch,
                            expected_finish_at=expected_finish_at,
                        )
                        payload = _build_lock_payload(
                            key,
                            eff_owner,
                            ttl_s,
                            now=now,
                            command=cmd_list[0],
                            heartbeat_seq=0,
                            pid=os.getpid(),
                            pgid=os.getpgrp(),
                            host=_local_host_id(),
                            authority_host=_local_host_id(),
                            workload=workload,
                            stage=norm_stage,
                            expected_finish_epoch=fin_ep,
                            phase=phase,
                            mode="run",
                            require_credentials=True,
                            generation=new_gen,
                            token_sha256=_token_digest(new_tok),
                            host_fingerprint=_local_host_fingerprint(),
                        )
                        payload["session_journal_id"] = opened_journal_id
                        _write_json_atomic(meta_path, payload)
                        acquired_fresh = True
                        lease_token = new_tok
                        lease_gen = new_gen
                        holder_snapshot = payload

                if not retry_wait:
                    lease_wait_ms = max(0, int((time.monotonic() - t_wait_start) * 1000))
                    if not lease_wait_recorded:
                        from .registry import note_lease_wait_ms

                        note_lease_wait_ms(lease_wait_ms)
                        lease_wait_recorded = True
                    break

                # Drop exec lock while waiting for persistent lease holder to release.
                try:
                    fcntl.flock(exec_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                remaining = wait_deadline - time.monotonic()
                if remaining <= 0:
                    waited_ms = max(0, int((time.monotonic() - t_wait_start) * 1000))
                    holder = _read_live_holder_metadata(meta_path, mutex_path)
                    raise _lock_wait_error(
                        f"timed out waiting for device {key} lock to clear",
                        reason="timeout",
                        holder=holder,
                        waited_ms=waited_ms,
                    )
                sleep_s = min(remaining, poll_delay * random.uniform(0.8, 1.2))
                stop_cancel.wait(timeout=sleep_s)
                if stop_cancel.is_set():
                    raise LockError("cancelled while waiting for device lock", reason="cancelled", retryable=True)
                poll_delay = min(0.25, poll_delay * 1.5)

        child_env = dict(base_env)
        child_env[ENV_LEASE_TOKEN] = str(lease_token or "")
        child_env[ENV_LEASE_GENERATION] = str(lease_gen or 0)
        child_env[ENV_LEASE_OWNER] = eff_owner
        child_env[ENV_LEASE_DEVICE] = key
        child_env["PHONELAB_LOCK_DIR"] = str(resolved)
        if opened_journal_id is not None:
            child_env[ENV_SESSION_JOURNAL_ID] = opened_journal_id

        popen_stdout = stdout
        stdout_pipe_sink = None
        if stdout is not None and not isinstance(stdout, int) and not _stream_has_fileno(stdout):
            popen_stdout = subprocess.PIPE
            stdout_pipe_sink = stdout

        proc = subprocess.Popen(
            cmd_list,
            env=child_env,
            start_new_session=True,
            stdout=popen_stdout,
            stderr=stderr,
            text=stdout_pipe_sink is not None,
        )
        if stdout_pipe_sink is not None and proc.stdout is not None:
            def _drain_stdout() -> None:
                try:
                    for chunk in proc.stdout:
                        stdout_pipe_sink.write(chunk)
                except Exception:
                    pass
            stdout_drain_thread = threading.Thread(target=_drain_stdout, name=f"phonelab-out-{key}", daemon=True)
            stdout_drain_thread.start()
        child_pgid = proc.pid
        if acquired_fresh and lease_token is not None and lease_gen is not None:
            with _mutex(mutex_path):
                cur = _read_json_nofollow(meta_path)
                if cur is not None and cur.get("generation") == lease_gen:
                    cur["managed_pgid"] = child_pgid
                    _write_json_atomic(meta_path, cur)
                    holder_snapshot = cur

            def _heartbeat_loop() -> None:
                nonlocal heartbeat_count
                while not hb_stop.wait(timeout=eff_hb):
                    if stop_cancel.is_set():
                        return
                    try:
                        renew_lock(
                            key,
                            owner=eff_owner,
                            ttl_s=ttl_s,
                            lock_dir=resolved,
                            phase=phase,
                            managed_pgid=child_pgid,
                            token=lease_token,
                            generation=lease_gen,
                        )
                        heartbeat_count += 1
                    except LockError:
                        heartbeat_lost.set()
                        stop_cancel.set()
                        return

            hb_thread = threading.Thread(target=_heartbeat_loop, name=f"phonelab-hb-{key}", daemon=True)
            hb_thread.start()

        while proc.poll() is None:
            if stop_cancel.is_set() or heartbeat_lost.is_set():
                quiesced = _terminate_and_confirm_quiescence(
                    proc,
                    child_pgid,
                    grace_s=grace_s,
                    kill_timeout_s=kill_timeout_s,
                )
                break
            time.sleep(0.02)
        else:
            # Child exited normally; confirm no background descendants survived in its process group.
            if child_pgid is not None and _pgid_is_alive(child_pgid):
                quiesced = _terminate_and_confirm_quiescence(
                    proc,
                    child_pgid,
                    grace_s=grace_s,
                    kill_timeout_s=kill_timeout_s,
                )

        if heartbeat_lost.is_set():
            quarantine_reason_out = "heartbeat_lost"
            exit_code = LOCK_EXIT_CODE
        elif not quiesced:
            quarantine_reason_out = "unresolved_workload"
            exit_code = LOCK_EXIT_CODE
        elif received_signal:
            exit_code = 128 + received_signal[0]
        elif stop_cancel.is_set():
            exit_code = 130
        else:
            exit_code = int(proc.returncode) if proc.returncode is not None else 1

    except BaseException:
        if proc is not None and child_pgid is not None:
            quiesced = _terminate_and_confirm_quiescence(
                proc,
                child_pgid,
                grace_s=grace_s,
                kill_timeout_s=kill_timeout_s,
            )
            if not quiesced:
                quarantine_reason_out = "unresolved_workload"
        raise
    finally:
        if not nested and not lease_wait_recorded:
            from .registry import note_lease_wait_ms

            wait_ms_final = max(0, int((time.monotonic() - t_wait_start) * 1000))
            note_lease_wait_ms(wait_ms_final)
            lease_wait_recorded = True
        hb_stop.set()
        if hb_thread is not None:
            hb_thread.join(timeout=2.0)

        # Finalize ONLY the journal opened by this invocation (child never finalizes outer session!).
        if opened_journal_id is not None:
            try:
                j_res = finalize_journal(
                    key,
                    lock_dir=resolved,
                    journal_id=opened_journal_id,
                    adb=adb,
                    recovery_mode=False,
                    drain_timeout_s=drain_timeout_s,
                    require_confirmed_identity=True,
                    value_reader=value_reader,
                    value_writer=value_writer,
                    process_stopper=process_stopper,
                    file_remover=file_remover,
                    identity_probe=identity_probe,
                    is_safe_inactive=is_safe_inactive,
                )
                journal_finalized = bool(j_res.get("finalized", False))
            except OwnerHandoff as exc:
                journal_finalized = False
                handoff_out = exc.to_payload(command="lock run")
                exit_code = OWNER_HANDOFF_EXIT_CODE
                if acquired_fresh and quarantine_reason_out is None:
                    quarantine_reason_out = "wait_restore"

        if acquired_fresh:
            if quarantine_reason_out is not None or not quiesced:
                reason = quarantine_reason_out or "unresolved_workload"
                with _mutex(mutex_path):
                    _persist_quarantine_direct(
                        key=key,
                        meta_path=meta_path,
                        token_path=token_path,
                        quarantine_path=quarantine_path,
                        reason=reason,
                        holder=holder_snapshot,
                        managed_pgid=child_pgid,
                    )
                quarantined_out = True
            else:
                try:
                    release_lock(
                        key,
                        owner=eff_owner,
                        lock_dir=resolved,
                        token=lease_token,
                        generation=lease_gen,
                        finalize_journal_on_release=False,
                    )
                except LockError:
                    with _mutex(mutex_path):
                        _persist_quarantine_direct(
                            key=key,
                            meta_path=meta_path,
                            token_path=token_path,
                            quarantine_path=quarantine_path,
                            reason="unresolved_workload",
                            holder=holder_snapshot,
                            managed_pgid=child_pgid,
                        )
                    quarantined_out = True
                    quarantine_reason_out = "unresolved_workload"

        if exec_fd is not None:
            try:
                fcntl.flock(exec_fd, fcntl.LOCK_UN)
            finally:
                os.close(exec_fd)

        if stdout_drain_thread is not None:
            stdout_drain_thread.join(timeout=1.0)
        if signals_installed:
            if old_sigint is not None:
                signal.signal(signal.SIGINT, old_sigint)
            if old_sigterm is not None:
                signal.signal(signal.SIGTERM, old_sigterm)

    result: dict[str, Any] = {
        "ok": exit_code == 0 and not quarantined_out and handoff_out is None,
        "exit_code": exit_code,
        "device": key,
        "owner": eff_owner,
        "generation": lease_gen,
        "nested": not acquired_fresh,
        "lease_wait_ms": lease_wait_ms,
        "cancelled": bool(stop_cancel.is_set()),
        "heartbeat_lost": bool(heartbeat_lost.is_set()),
        "heartbeat_count": heartbeat_count,
        "quiesced": quiesced,
        "quarantined": quarantined_out,
        "quarantine_reason": quarantine_reason_out,
        "journal_id": opened_journal_id,
        "journal_mode": opened_journal_mode,
        "journal_finalized": journal_finalized,
    }
    if handoff_out is not None:
        result["handoff"] = handoff_out
    return result


@contextmanager
def device_guard(
    adb: Any,
    *,
    owner: str | None = None,
    lock_dir: str | Path | None = None,
    ttl_s: float = DEFAULT_SHORT_LEASE_TTL_S,
    wait_timeout_s: float | None = None,
    command: str = "",
    workload: str | None = None,
    phase: str | None = None,
    check_busy: bool = True,
    busy_patterns: Sequence[str] = DEFAULT_BUSY_PROCESSES,
    no_lock: bool = False,
    token: str | None = None,
    generation: int | None = None,
    pool_host: str | None = None,
    env: Mapping[str, str] | None = None,
    fs_type_probe: Callable[[Path], str | None] | None = None,
    open_journal_if_fresh: bool = False,
) -> Iterator[dict[str, Any] | None]:
    """Cooperative whole-device execution guard with auto short leases, credentials, and helper exemption.

    - Enforces D3 single-host authority (local ADB server, local FS, matching authority host).
    - Transitions expired or dead-PID holders into dirty-device `quarantined` state (never blind takeover).
    - Checks D9 unresolved journals before admitting new work.
    - Supports nested reuse inside `lock run` via `PHONELAB_LEASE_TOKEN` + `PHONELAB_LEASE_GENERATION`.
    - Acquires an automatic short lease (`LOCK_EX` on `.<device>.exec.lock`) when unleased and releases
      it with ownership/token/generation verification on exit.
    - Re-checks monotonic generation under mutex before yielding.
    - Exempts only demonstrably session-owned helper processes, and idle background UI apps when the
      caller already holds the lease, from busy guards.
    """
    if no_lock:
        yield None
        return

    from .journal import finalize_journal, list_journal_paths, open_session_journal

    key = device_lock_key(adb)
    resolved = _ensure_lock_dir(resolve_lock_dir(lock_dir))
    validate_authority(resolved, pool_host=pool_host, env=env, fs_type_probe=fs_type_probe)

    meta_path, mutex_path, exec_path, quarantine_path = _paths_for(resolved, key)
    token_path, gen_path, _uiauto_path = _aux_paths_for(resolved, key)
    eff_env = os.environ if env is None else env
    env_tok, env_gen, env_owner, _env_pgid = _read_env_credentials(key, eff_env)
    eff_tok = token if token is not None else env_tok
    eff_gen = generation if generation is not None else env_gen
    eff_owner = owner or env_owner or f"phonelab-{os.getpid()}"
    if wait_timeout_s is None:
        raw_wait = eff_env.get(ENV_LOCK_WAIT_S)
        try:
            eff_wait = float(raw_wait) if raw_wait and raw_wait.strip() else 0.0
        except ValueError:
            eff_wait = 0.0
    else:
        eff_wait = max(0.0, float(wait_timeout_s))

    eff_phase = phase if phase is not None else ("ui" if command in _UI_COMMANDS else "compute")
    acquired_by_guard = False
    acquired_token: str | None = None
    acquired_gen: int | None = None
    opened_journal_id: str | None = None
    guard_tok_reset: contextvars.Token[tuple[str, int, str] | None] | None = None
    existing_snapshot: dict[str, Any] | None = None
    lock_info: dict[str, Any]
    exec_fd: int | None = None
    reuse_via_credentials = False

    # Fast check: valid nested credentials matching an active lease bypass exec.lock re-acquisition.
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
                _assert_not_symlink(token_path)
                token_path.unlink(missing_ok=True)
                raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")
        if _is_active_quarantine(quarantine, now=now):
            raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")
        if existing is not None:
            check_authority_host(pool_host=pool_host, existing_lock=existing, lock_root=resolved)
            if _record_is_nested_match(key, existing, owner=owner, token=eff_tok, generation=eff_gen):
                reuse_via_credentials = True
                existing_snapshot = existing
                lock_info = _sanitize_lock_record(existing) or existing

    if not reuse_via_credentials:
        exec_fd = _open_nofollow_rw(exec_path)
        t_guard_wait = time.monotonic()
        try:
            _acquire_flock_with_deadline(exec_fd, fcntl.LOCK_EX, wait_timeout_s=eff_wait)
        except LockError as exc:
            os.close(exec_fd)
            exec_fd = None
            if exc.reason in ("timeout", "locked"):
                waited_ms = max(0, int((time.monotonic() - t_guard_wait) * 1000))
                holder = _read_live_holder_metadata(meta_path, mutex_path)
                base_msg = (
                    f"timed out waiting for exclusive device {key} lock"
                    if exc.reason == "timeout"
                    else f"device {key} has an exclusive execution lock"
                )
                raise _lock_wait_error(
                    base_msg,
                    reason=exc.reason,
                    holder=holder,
                    waited_ms=waited_ms,
                ) from None
            raise
        except BaseException:
            os.close(exec_fd)
            raise
        finally:
            from .registry import note_lease_wait_ms

            note_lease_wait_ms(max(0, int((time.monotonic() - t_guard_wait) * 1000)))

    try:
        if not reuse_via_credentials:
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
                        _assert_not_symlink(token_path)
                        token_path.unlink(missing_ok=True)
                        raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")

                if _is_active_quarantine(quarantine, now=now):
                    raise LockError(_quarantine_error_message(key, quarantine), reason="quarantined")

                if existing is not None:
                    check_authority_host(pool_host=pool_host, existing_lock=existing, lock_root=resolved)
                    if _record_is_nested_match(key, existing, owner=owner, token=eff_tok, generation=eff_gen):
                        existing_snapshot = existing
                        lock_info = _sanitize_lock_record(existing) or existing
                    elif (
                        owner is not None
                        and not existing.get("require_credentials")
                        and existing.get("owner") == owner
                        and eff_tok is None
                        and eff_gen is None
                    ):
                        existing_snapshot = existing
                        lock_info = _sanitize_lock_record(existing) or existing
                    else:
                        holder = _build_holder_wait_metadata(existing, now=now)
                        raise _lock_wait_error(
                            f"device {key} is locked",
                            reason="locked",
                            holder=holder,
                            fallback_msg=f"device {key} is locked by {existing.get('owner')!r} until {existing.get('expires_at')}",
                        )
                else:
                    # D9: Block new work when unresolved journals exist for this device.
                    unresolved = list_journal_paths(resolved, key)
                    if unresolved:
                        raise OwnerHandoff(
                            WAIT_RESTORE,
                            device=key,
                            explanation="Unresolved session journal(s) block new work until recovery completes.",
                            details={"journal_ids": [d.get("journal_id") for _p, d in unresolved]},
                        )
                    new_gen = _next_generation(gen_path, existing)
                    new_tok = secrets.token_hex(32)
                    _write_private_text_atomic(token_path, new_tok + "\n")
                    eff_mode = "run" if open_journal_if_fresh else "auto_short"
                    raw_lock = _build_lock_payload(
                        key,
                        eff_owner,
                        ttl_s,
                        now=now,
                        command=command,
                        workload=workload,
                        phase=eff_phase,
                        pid=os.getpid(),
                        mode=eff_mode,
                        require_credentials=True,
                        generation=new_gen,
                        token_sha256=_token_digest(new_tok),
                        pgid=os.getpgrp(),
                        authority_host=_local_host_id(),
                        host_fingerprint=_local_host_fingerprint(),
                    )
                    if open_journal_if_fresh:
                        jrec = open_session_journal(
                            key,
                            owner=eff_owner,
                            generation=new_gen,
                            mode="run",
                            lock_dir=resolved,
                            adb=adb,
                            authority_host=_local_host_id(),
                        )
                        opened_journal_id = str(jrec["journal_id"])
                        raw_lock["session_journal_id"] = opened_journal_id
                    _write_json_atomic(meta_path, raw_lock)
                    acquired_by_guard = True
                    acquired_token = new_tok
                    acquired_gen = new_gen
                    existing_snapshot = raw_lock
                    lock_info = _sanitize_lock_record(raw_lock) or raw_lock
                    lock_info["lock_dir"] = str(resolved)
                    if opened_journal_id is not None:
                        lock_info["session_journal_id"] = opened_journal_id
                        guard_tok_reset = _ACTIVE_GUARD_TOKEN.set((key, new_gen, new_tok))

        # Re-check generation before execution to rule out stale takeover races.
        with _mutex(mutex_path):
            check_now = _read_json_nofollow(meta_path)
            if check_now is None:
                raise LockError(f"lease disappeared for device {key} before execution", reason="generation_mismatch")
            expected_gen = acquired_gen if acquired_by_guard else (existing_snapshot or {}).get("generation")
            if expected_gen is not None and check_now.get("generation") != expected_gen:
                raise LockError(f"lease generation changed for device {key} before execution", reason="generation_mismatch")

        if check_busy:
            try:
                rows = _busy_process_rows(adb, busy_patterns)
            except AdbError as exc:
                raise LockError(f"busy process check failed: {exc}", reason="busy_check_failed") from None
            # Exempt only demonstrably session-owned helper processes (never compute jobs or foreign callers).
            if (
                not acquired_by_guard
                and command in _UI_COMMANDS
                and is_session_owned_helper(
                    existing_snapshot,
                    device=key,
                    owner=owner or env_owner,
                    token=eff_tok,
                    generation=eff_gen,
                )
            ):
                rows = [row for row in rows if row[0] not in _UI_PROCESSES]
            elif not acquired_by_guard:
                # The caller was admitted under an existing lease: leftover idle apps are not contention.
                rows = [
                    row for row in rows if row[0] not in _UI_PROCESSES or not _is_idle_background_app(adb, row[1])
                ]
            busy = list(dict.fromkeys(name for name, _cols in rows))
            if busy:
                raise LockError(
                    f"device {key} is busy with running processes: {', '.join(busy)}",
                    reason="busy",
                )

        yield lock_info
    finally:
        if guard_tok_reset is not None:
            _ACTIVE_GUARD_TOKEN.reset(guard_tok_reset)
        handoff_exc: OwnerHandoff | None = None
        if opened_journal_id is not None:
            try:
                finalize_journal(
                    key,
                    lock_dir=resolved,
                    journal_id=opened_journal_id,
                    adb=adb,
                    recovery_mode=False,
                    require_confirmed_identity=True,
                )
            except OwnerHandoff as exc:
                handoff_exc = exc
        if acquired_by_guard:
            try:
                if handoff_exc is not None:
                    with _mutex(mutex_path):
                        _persist_quarantine_direct(
                            key=key,
                            meta_path=meta_path,
                            token_path=token_path,
                            quarantine_path=quarantine_path,
                            reason="wait_restore",
                            holder=existing_snapshot,
                        )
                else:
                    release_lock(
                        key,
                        owner=eff_owner,
                        lock_dir=resolved,
                        token=acquired_token,
                        generation=acquired_gen,
                        finalize_journal_on_release=False,
                    )
            except Exception:
                pass
        if exec_fd is not None:
            try:
                fcntl.flock(exec_fd, fcntl.LOCK_UN)
            finally:
                os.close(exec_fd)
        if handoff_exc is not None:
            raise handoff_exc
