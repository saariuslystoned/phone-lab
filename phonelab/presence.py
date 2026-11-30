"""Multi-viewer presence tracking on a shared machine: heartbeats, PID checks, pruning."""
from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

SCHEMA = "phone-lab.viewer.v1"
HEARTBEAT_EVERY_S = 5.0
STALE_AFTER_S = 30.0


def _default_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


class ViewerPresence:
    def __init__(self, device_dir: Path, host: str, port: int, device_tag: str,
                 pid: int | None = None, clock: Callable[[], float] = time.time,
                 pid_alive: Callable[[int], bool] | None = None) -> None:
        self.device_dir = Path(device_dir)
        self.host = host
        self.port = port
        self.device_tag = device_tag
        self.pid = os.getpid() if pid is None else pid
        self.clock = clock
        self.pid_alive = pid_alive if pid_alive is not None else _default_pid_alive
        self.started_at: float | None = None
        self.last_beat_at: float = 0.0
        self.dir = self.device_dir / "viewers"
        self.path = self.dir / f"{self.pid}.json"
        self._lock_path = self.dir / ".lock"

    @contextmanager
    def _exclusive(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        handle = open(self._lock_path, "a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def _write_file(self, now: float) -> None:
        with self._exclusive():
            self._write_unlocked(now)

    def _write_unlocked(self, now: float) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        payload = {
            "schema": SCHEMA,
            "pid": self.pid,
            "host": self.host,
            "port": self.port,
            "url": f"http://{self.host}:{self.port}/",
            "device_tag": self.device_tag,
            "started_at": self.started_at if self.started_at is not None else now,
            "heartbeat_at": now,
        }
        tmp.write_text(json.dumps(payload, indent=2) + "\n")
        os.replace(tmp, self.path)

    def start(self) -> None:
        now = self.clock()
        self.started_at = now
        self.last_beat_at = now
        self._write_file(now)

    def beat(self, force: bool = False) -> None:
        now = self.clock()
        if force or (now - self.last_beat_at >= HEARTBEAT_EVERY_S):
            self.last_beat_at = now
            if self.started_at is None:
                self.started_at = now
            self._write_file(now)

    def _read_viewer(self, path: Path) -> tuple[int, float, str] | None:
        try:
            data = json.loads(path.read_text())
            return int(data["pid"]), float(data["heartbeat_at"]), str(data["url"])
        except (ValueError, KeyError, TypeError, OSError):
            return None

    def others(self) -> list[dict]:
        if not self.dir.is_dir():
            return []
        with self._exclusive():
            return self._others_unlocked()

    def _others_unlocked(self) -> list[dict]:
        now = self.clock()
        live: list[dict] = []
        for path in sorted(self.dir.glob("*.json")):
            if path.name == self.path.name:
                continue
            loaded = self._read_viewer(path)
            if loaded is None:
                continue
            pid, heartbeat_at, url = loaded
            if pid == self.pid:
                continue
            age = now - heartbeat_at
            alive = self.pid_alive(pid)
            if not alive or age >= STALE_AFTER_S:
                # The file can be rewritten between the stale read and the unlink.
                again = self._read_viewer(path)
                if again is None:
                    continue
                pid, heartbeat_at, url = again
                if pid == self.pid:
                    continue
                age = now - heartbeat_at
                alive = self.pid_alive(pid)
                if not alive or age >= STALE_AFTER_S:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    continue
            live.append({
                "pid": pid,
                "url": url,
                "heartbeat_age_s": round(max(0.0, age), 1),
            })
        return live

    def stop(self) -> None:
        if not self.dir.exists() and not self.path.exists():
            return
        with self._exclusive():
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
