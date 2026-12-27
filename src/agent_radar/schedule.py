"""Cross-platform single-run lock for scheduled scans."""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .util import to_iso


class RunLockedError(Exception):
    """Raised when another agent-radar run holds the lock."""

    def __init__(self, path: Path, owner: dict[str, object] | None = None) -> None:
        self.path = path
        self.owner = owner or {}
        detail = ""
        if self.owner:
            detail = f" (pid={self.owner.get('pid')}, started_at={self.owner.get('started_at')})"
        super().__init__(f"another run is already active; lock: {path}{detail}")


@dataclass
class RunLock:
    path: Path
    ttl_seconds: int = 43200
    token: str = ""

    def __post_init__(self) -> None:
        if not self.token:
            self.token = uuid.uuid4().hex

    def __enter__(self) -> RunLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _attempt in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._remove_if_stale():
                    continue
                raise RunLockedError(self.path, self._read_owner()) from None
            try:
                payload = {
                    "pid": os.getpid(),
                    "started_at": to_iso(datetime.now().astimezone()),
                    "token": self.token,
                }
                os.write(fd, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            finally:
                os.close(fd)
            return self
        raise RunLockedError(self.path, self._read_owner())

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        try:
            owner = self._read_owner()
            if owner.get("token") == self.token:
                self.path.unlink(missing_ok=True)
        except OSError:
            pass

    def _read_owner(self) -> dict[str, object]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError:
            return {}
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return value if isinstance(value, dict) else {}

    def _remove_if_stale(self) -> bool:
        try:
            age = time.time() - self.path.stat().st_mtime
        except OSError:
            return True
        if age <= self.ttl_seconds:
            return False
        try:
            self.path.unlink()
        except OSError:
            return False
        return True


def next_daily_run(daily_at: str | None, timezone_name: str, now: datetime) -> datetime | None:
    """Return the next occurrence of a local HH:MM schedule in UTC."""
    if not daily_at:
        return None
    hour_text, minute_text = daily_at.split(":", 1)
    hour, minute = int(hour_text), int(minute_text)
    zone = ZoneInfo(timezone_name)
    local_now = now.astimezone(zone)
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= local_now:
        candidate = candidate + timedelta(days=1)
    return candidate.astimezone(ZoneInfo("UTC"))


def lock_status(path: Path) -> dict[str, Any]:
    """Read the current lock without creating or modifying it."""
    try:
        stat = path.stat()
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"held": False, "path": str(path)}
    except OSError as exc:
        return {"held": True, "path": str(path), "error": f"{type(exc).__name__}: {exc}"}
    try:
        owner = json.loads(raw)
    except json.JSONDecodeError:
        owner = {}
    if not isinstance(owner, dict):
        owner = {}
    return {
        "held": True,
        "path": str(path),
        "age_seconds": max(0, int(time.time() - stat.st_mtime)),
        "owner": owner,
    }
