"""How many events this install has lost, and how many damaged spools it has set aside, since it was installed.

Two whole numbers in a small file beside the spool, `<spool>.losses`. They are kept apart from the spool because they
must outlive it (a damaged spool is set aside), and written over themselves in a file of a fixed size because a full
disk refuses new blocks but takes a write to old ones. So the file is made at the first start, while there is space.

The totals only rise, and core shows what they rose by (docs/EVENT-SCHEMA.md, `events_lost`). A file that cannot be read
counts from zero again, and one that cannot be written keeps the count in memory: neither ever stops the node.
"""
from __future__ import annotations

import json
import logging
import os

log = logging.getLogger("signalweave.edge")
SIZE = 128  # bytes; both numbers fit with room to spare
LIMIT = 10**12  # below the largest number an event may carry


class LossRecord:
    def __init__(self, path: str | None):
        self.path = path
        self.lost = self.damaged = 0
        self._warned = False
        if path:
            self._read(path)
            self._write()

    def _read(self, path: str) -> None:
        try:
            with open(path, "rb") as f:
                kept = json.loads(f.read(SIZE))
            lost, damaged = kept["lost"], kept["damaged"]
            if not all(type(n) is int and 0 <= n <= LIMIT for n in (lost, damaged)):
                raise ValueError("not a count")
            self.lost, self.damaged = lost, damaged
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("the count of lost events cannot be read: counting from zero again")

    def _write(self) -> None:
        if not self.path:
            return
        body = json.dumps({"lost": min(self.lost, LIMIT), "damaged": min(self.damaged, LIMIT)}).encode()
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                os.pwrite(fd, body.ljust(SIZE), 0)
            finally:
                os.close(fd)
        except OSError as exc:
            if not self._warned:
                self._warned = True
                log.warning("the count of lost events cannot be kept (%s): a restart forgets it", type(exc).__name__)

    def add(self, *, lost: int = 0, damaged: int = 0) -> None:
        if lost or damaged:
            self.lost += lost
            self.damaged += damaged
            self._write()
