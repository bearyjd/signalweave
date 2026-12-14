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


def load_instance(path: str | None) -> int:
    """The number kept in `path`, made and stored on first use. If it cannot be kept (or there is no path),
    a number for this process only, with a warning. Never raises for file trouble."""
    fresh = secrets.randbelow(MAX_INSTANCE) + 1
    try:
        if not path:
            raise OSError("no file")
        try:
            with open(path, "rb") as f:
                kept = int(f.read(32))
            if 0 < kept <= MAX_INSTANCE:
                return kept
        except (FileNotFoundError, ValueError):  # first start, or not a number: write one
            pass
        _write(Path(path), fresh)
    except OSError as exc:
        log.warning("cannot keep the instance number (%s): using one for this run only", type(exc).__name__)
    return fresh


def _write(path: Path, value: int) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".instance-")  # mode 0600
    try:
        with os.fdopen(fd, "w") as f:
            f.write(f"{value}\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise
