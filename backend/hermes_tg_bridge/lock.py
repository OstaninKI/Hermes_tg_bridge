"""flock-based lock to prevent concurrent bridge instances for one Telegram session."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path


class ProcessLockError(RuntimeError):
    """Raised when a live process already holds the lock."""


class ProcessLock:
    def __init__(self, path: str | Path | None) -> None:
        self._path = Path(path).expanduser().resolve() if path else None
        self._fd: int | None = None

    @property
    def path(self) -> Path | None:
        return self._path

    def acquire(self) -> None:
        if self._path is None or self._fd is not None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # flock is released by the kernel when the process dies, so a stale file
        # never blocks and two racing processes cannot both win.
        fd = os.open(str(self._path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            holder = ""
            try:
                holder = os.pread(fd, 32, 0).decode("ascii", "ignore").strip()
            except OSError:
                pass
            os.close(fd)
            suffix = f" by PID {holder}" if holder.isdigit() else ""
            raise ProcessLockError(f"Bridge lock is already held{suffix}: {self._path}")
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))  # informational only
        except OSError:
            pass
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
