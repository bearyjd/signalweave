"""How many events this install has lost, and how many damaged spools it has set aside, since it was installed.

Whole numbers in a small file beside the spool, `<spool>.losses`. They are kept apart from the spool because they
must outlive it (a damaged spool is set aside), and written over themselves in a file of a fixed size because a full
disk refuses new blocks but takes a write to old ones. So the file is made at the first start, while there is space.

The totals only rise, and core shows what they rose by (docs/EVENT-SCHEMA.md, `events_lost`). A file that cannot be read
counts from zero again, and one that cannot be written keeps the count in memory and is tried again (`retry`): neither
ever stops the node.

The file also holds the install's number (ADR-0016). Totals of another install, on a cloned disk that was given a new
number, are not this one's: core would take them for a new loss.
"""
from __future__ import annotations

import json
import logging
import os
import time

log = logging.getLogger("signalweave.edge")
SIZE = 128  # bytes; the numbers fit with room to spare
LIMIT = 10**12  # below the largest number an event may carry


class LossRecord:
    RETRY_S = 5.0  # between tries to write a file that failed

    def __init__(self, path: str | None):
        self.path = path
        self.lost = self.damaged = 0
        self.instance = 0  # 0: not known
        self.saved = True
        self._retry_at = 0.0
        self._warned = False
        if path:
            self._read(path)
        self._before = (self.lost, self.damaged)  # from earlier runs
        self._write()

    def _read(self, path: str) -> None:
        try:
            with open(path, "rb") as f:
                kept = json.loads(f.read(SIZE))
            lost, damaged, instance = kept["lost"], kept["damaged"], kept.get("instance", 0)
            if not all(type(n) is int and 0 <= n <= LIMIT for n in (lost, damaged, instance)):
                raise ValueError("not a count")
            self.lost, self.damaged, self.instance = lost, damaged, instance
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("the count of lost events cannot be read: counting from zero again")

    def _write(self) -> None:
        if not self.path:
            return
        body = json.dumps({"lost": min(self.lost, LIMIT), "damaged": min(self.damaged, LIMIT),
                           "instance": self.instance}).encode()
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                if os.pwrite(fd, body.ljust(SIZE), 0) != SIZE:
                    raise OSError("only a part was written")
            finally:
                os.close(fd)
            self.saved, self._warned = True, False
        except OSError as exc:
            self.saved, self._retry_at = False, time.monotonic() + self.RETRY_S
            if not self._warned:
                self._warned = True
                log.warning("the count of lost events cannot be kept (%s): a restart forgets it", type(exc).__name__)

    def retry(self) -> None:
        """Call often: writes totals that could not be written before, without waiting for the next loss."""
        if not self.saved and time.monotonic() >= self._retry_at:
            self._write()

    def bind(self, instance: int) -> None:
        """Say which install this is. The totals of another one are dropped, except what was counted since this
        process started."""
        if not instance or instance == self.instance:
            return
        if self.instance:
            self.lost -= self._before[0]
            self.damaged -= self._before[1]
        self._before = (0, 0)
        self.instance = instance
        self._write()

    def add(self, *, lost: int = 0, damaged: int = 0) -> None:
        if lost or damaged:
            self.lost += lost
            self.damaged += damaged
            self._write()
