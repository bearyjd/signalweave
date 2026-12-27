"""Private folders in which a file with stored data is put together, such as a handover bundle (ADR-0050). The process
that uses one holds a lock on it. One whose process is gone holds copies that no deletion reaches, so it is removed:
when the API starts, before the next is made, and with every retention sweep and deletion."""
from __future__ import annotations

import fcntl
import os
import shutil
import tempfile
import time
from pathlib import Path

PREFIX = ".signalweave-work-"
UNLOCKED_S = 60  # a folder without a lock file is being made, or its maker died in that moment


def parent_of(database: str) -> Path:
    """Beside a database file (a container's /tmp is memory), else the system's temporary folder."""
    if "://" in database or database == ":memory:":
        return Path(tempfile.gettempdir())
    return Path(database).resolve().parent


def clear(parent: Path) -> None:
    """Remove the folders that nobody holds."""
    for folder in parent.glob(f"{PREFIX}*"):
        try:
            try:
                fd = os.open(folder / "lock", os.O_RDWR)
            except FileNotFoundError:
                if time.time() - folder.stat().st_mtime > UNLOCKED_S:
                    shutil.rmtree(folder, ignore_errors=True)
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(folder, ignore_errors=True)
            finally:
                os.close(fd)
        except OSError:  # held, or not ours to touch
            pass


class WorkFolder:
    """`path`, mode 0700, locked until `remove`."""

    def __init__(self, database: str):
        parent = parent_of(database)
        clear(parent)
        self.path = Path(tempfile.mkdtemp(prefix=PREFIX, dir=parent))
        self._fd = os.open(self.path / "lock.new", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        os.rename(self.path / "lock.new", self.path / "lock")

    def remove(self) -> None:
        if self._fd >= 0:
            shutil.rmtree(self.path, ignore_errors=True)
            os.close(self._fd)
            self._fd = -1
