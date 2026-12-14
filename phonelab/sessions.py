"""On-disk registry of Cua sessions that phone-lab created or drives."""
from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class SessionRecord:
    session_id: str
    label: str | None
    display_id: int | None
    package: str | None
    target_id: str | None
    state: str
    lease_remaining_ms: int
    lease_checked_at: float
    last_action: dict | None
    owner: str
    updated_at: float
    device_tag: str | None = None

    def lease_remaining_now(self, now: float | None = None) -> int:
        elapsed_ms = ((now if now is not None else time.time()) - self.lease_checked_at) * 1000
        return max(0, int(self.lease_remaining_ms - elapsed_ms))

    def to_json(self) -> dict:
        return asdict(self)


def _require_segment(value: str, what: str) -> None:
    """Reject empty names and any name that is not one path segment."""
    if not isinstance(value, str) or value in ("", ".", ".."):
        raise ValueError(f"unsafe {what}")
    if "/" in value or "\\" in value or "\x00" in value or any(ord(ch) < 32 for ch in value):
        raise ValueError(f"unsafe {what}")


class Registry:
    def __init__(self, runs_root: Path, device_tag: str | None = None) -> None:
        runs_root = Path(runs_root)
        if device_tag is None:
            self.device_tag = None
            self.dir = runs_root / "sessions"
            self.legacy_dir: Path | None = None
        else:
            _require_segment(device_tag, "device_tag")
            root = runs_root.resolve()
            tagged = (runs_root / device_tag).resolve()
            if not tagged.is_relative_to(root):
                raise ValueError("unsafe device_tag")
            self.device_tag = device_tag
            self.dir = runs_root / device_tag / "sessions"
            self.legacy_dir = runs_root / "sessions"
        # The lock lives beside the session directory. A lock file inside it
        # would show up as a registry entry.
        self._lock_path = self.dir.parent / ".sessions.lock"

    @contextmanager
    def _exclusive(self):
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self._lock_path, "a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def _session_file(self, session_id: str) -> Path:
        _require_segment(session_id, "session_id")
        path = self.dir / f"{session_id}.json"
        if path.resolve().parent != self.dir.resolve():
            raise ValueError("unsafe session_id")
        return path

    def _write_unlocked(self, rec: SessionRecord) -> Path:
        if rec.device_tag is None:
            rec.device_tag = self.device_tag
        path = self._session_file(rec.session_id)
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            tmp.write_text(json.dumps(rec.to_json(), indent=2) + "\n")
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return path

    def write(self, rec: SessionRecord) -> Path:
        with self._exclusive():
            return self._write_unlocked(rec)

    def record_last_action(self, session_id: str, last_action: dict, updated_at: float) -> SessionRecord | None:
        """Attach a finished action to the session still on disk.

        The caller may have loaded the record before a slow device call. A renew
        or stop that landed during that call must win: reload under the registry
        lock, and skip the write when the session is no longer active.
        """
        with self._exclusive():
            path = self._session_file(session_id)
            if not path.is_file():
                return None
            try:
                rec = SessionRecord(**json.loads(path.read_text()))
            except (ValueError, TypeError, OSError):
                return None
            if rec.session_id != session_id or rec.state != "active":
                return None
            rec.last_action = last_action
            rec.updated_at = max(float(rec.updated_at), float(updated_at))
            self._write_unlocked(rec)
            return rec

    def load_all(self) -> list[SessionRecord]:
        records: list[SessionRecord] = []
        dirs = [self.dir]
        if self.legacy_dir is not None and self.legacy_dir != self.dir:
            dirs.append(self.legacy_dir)
        seen_ids: set[str] = set()
        for d in dirs:
            if not d.is_dir():
                continue
            for path in sorted(d.glob("*.json")):
                try:
                    data = json.loads(path.read_text())
                    rec = SessionRecord(**data)
                except (ValueError, TypeError, OSError):
                    continue
                if self.device_tag is not None and rec.device_tag is not None and rec.device_tag != self.device_tag:
                    continue
                if rec.session_id in seen_ids:
                    continue
                seen_ids.add(rec.session_id)
                records.append(rec)
        return records

    def by_display(self) -> dict[int, SessionRecord]:
        latest: dict[int, SessionRecord] = {}
        for rec in self.load_all():
            if rec.state != "active" or rec.display_id is None:
                continue
            if rec.display_id not in latest or rec.updated_at > latest[rec.display_id].updated_at:
                latest[rec.display_id] = rec
        return latest
