"""Single-instance guard for a data directory.

Otto keeps everything in one SQLite file with one connection, an in-memory
approval gate, and per-process integration sessions. Two Ottos over the same
``~/.otto`` do not merge — they interleave writes and each believes it owns
the approval queue. Rather than pretend to support that, Otto takes an
advisory lock on the data directory and refuses to start twice.

The lock is a file holding the owning PID, released on clean shutdown. A
lock left behind by a crash is detected (the PID is gone) and reclaimed, so
a hard kill never requires manual cleanup.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import TracebackType
from typing import Self

import structlog

from otto.core.errors import ConfigurationError

logger = structlog.get_logger("otto.instance")


def _process_alive(pid: int) -> bool:
    """Whether a PID is running. Never raises for a PID we do not own."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False
    return True


class InstanceLock:
    """Advisory, PID-based lock over a data directory."""

    def __init__(self, data_dir: Path, *, name: str = "otto.lock") -> None:
        self.path = data_dir / name
        self._held = False

    def acquire(self) -> None:
        """Take the lock.

        Raises:
            ConfigurationError: another live Otto owns this data directory.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        existing = self._read_pid()
        if existing is not None and existing != os.getpid() and _process_alive(existing):
            raise ConfigurationError(
                f"Another Otto (pid {existing}) is already using "
                f"{self.path.parent}. Two processes cannot share one data "
                f"directory safely — close the other one, or point this one "
                f"elsewhere with OTTO_DATA_DIR.",
                context={"lock": str(self.path), "pid": existing},
            )
        if existing == os.getpid():
            # Re-entrant within one process: allowed so a script can build a
            # Runtime more than once, but two live Runtimes still share one
            # database connection and one approval gate — avoid it.
            logger.warning("instance_lock_reentrant", pid=existing, lock=str(self.path))
        elif existing is not None and not _process_alive(existing):
            logger.info("instance_lock_reclaimed", stale_pid=existing)
        self.path.write_text(str(os.getpid()), encoding="utf-8")
        self._held = True

    def release(self) -> None:
        """Drop the lock if we still own it. Never raises."""
        if not self._held:
            return
        try:
            if self._read_pid() == os.getpid():
                self.path.unlink(missing_ok=True)
        except OSError:  # pragma: no cover — a locked-down FS at shutdown
            logger.warning("instance_lock_release_failed", lock=str(self.path))
        finally:
            self._held = False

    def _read_pid(self) -> int | None:
        try:
            return int(self.path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
