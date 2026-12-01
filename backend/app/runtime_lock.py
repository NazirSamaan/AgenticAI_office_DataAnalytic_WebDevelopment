"""Single-process enforcement.

Several Phase 1/2 controls are correct only for one server process:

* the paid-request semaphore (2) and the drain lock,
* the background worker,
* restart recovery, which assumes no other process owns the queue.

This lock makes that assumption enforceable: a second server on the same data
directory fails to start with a clear error instead of silently doubling the
concurrency ceiling. The lock is an OS file lock (``msvcrt`` on Windows,
``fcntl`` elsewhere), so it is released when the process exits.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from app.errors import ConfigError


class ProcessLock:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._handle = None
        self._locked = False

    @property
    def locked(self) -> bool:
        return self._locked

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+", encoding="utf-8")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write("0\n")  # a byte must exist before it can be locked
                handle.flush()
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise ConfigError(
                f"Another Nexus process is already using {self.path.parent}. "
                "Only one server process may run against a data directory "
                "(the concurrency ceiling, worker and recovery assume it)."
            ) from exc

        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        self._handle = handle
        self._locked = True

    def release(self) -> None:
        if not self._locked or self._handle is None:
            return
        try:
            self._handle.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()
            self._handle = None
            self._locked = False

    def __enter__(self) -> "ProcessLock":
        self.acquire()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()
