"""The install number of this node (ADR-0016): random, made once, kept beside the spool.

It tells two installs that use one node id apart. It is our own node's number, not a device identifier.
"""
from __future__ import annotations

import logging
import os
import secrets
import tempfile
from pathlib import Path

log = logging.getLogger("signalweave.edge")
MAX_INSTANCE = 2**31 - 1


def load_instance(path: str | None) -> tuple[int, bool]:
    """(number, kept). The number kept in `path`, made and stored on first use. If it cannot be kept (or
    there is no path), a number for this process only and False, with a warning: such a number must not
    go into event ids, or a restarted node would not make its own ids again. Never raises for file trouble."""
    fresh = secrets.randbelow(MAX_INSTANCE) + 1
    try:
        if not path:
            raise OSError("no file")
        return _read(path) or _write(Path(path), fresh), True
    except OSError as exc:
        log.warning("cannot keep the instance number (%s): event ids are made without it", type(exc).__name__)
    return fresh, False


def _read(path: str | Path) -> int | None:
    """The number in the file; None if there is no file or it holds no usable number."""
    try:
        with open(path, "rb") as f:
            kept = int(f.read(32))
    except (FileNotFoundError, ValueError):
        return None
    return kept if 0 < kept <= MAX_INSTANCE else None


def _write(path: Path, value: int) -> int:
    """Store `value` unless another process has just stored one. Returns the number now in the file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".instance-")  # mode 0600
    try:
        with os.fdopen(fd, "w") as f:
            f.write(f"{value}\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)  # unlike a rename, fails if the file is there: the first writer wins
            return value
        except FileExistsError:
            other = _read(path)
            if other:
                return other
        except OSError:  # a filesystem without hard links
            pass
        os.replace(tmp, path)  # replaces a file that holds no usable number
        return value
    finally:
        Path(tmp).unlink(missing_ok=True)
