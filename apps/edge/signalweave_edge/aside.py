"""Damaged spools that were set aside are deleted after 30 days (ADR-0025, docs/PRIVACY.md): they can hold readable
events, with presence and location.

Only the node's own names are looked at, `<spool>.damaged-<n>` for n up to the most it makes, with `-wal` and `-shm`.
A set that is still being set aside (`-part`), a link and anything that is not a plain file are left alone.

The 30 days are not read from the clock, because a node's clock can be wrong (a Pi has no battery for it). The node
adds up the time it can vouch for, in `<spool>.aside`: while it runs, the monotonic clock; from one start to the next,
what the clock says has passed, but at most a day. So a wrong clock adds at most one day for each start, and a node that
was switched off keeps its files longer. A file's own times are not used:
they say when it was last written, which can be long before it was set aside. A file that was changed, or a new one
under an old number, starts again from nothing.

Nothing here raises, and a record that cannot be read or written only makes deletion later. The counts of lost events
and of damaged spools (`losses.py`) are what happened, and a deletion changes neither.
"""
from __future__ import annotations

import json
import logging
import os
import stat
import time

log = logging.getLogger("signalweave.edge")
KEEP_S = 30 * 86400.0
EVERY_S = 3600.0  # between looks
GAP_S = 86400.0  # the most that is believed of the clock from one start to the next
SIZE = 4096  # bytes, written over themselves as `losses.py` does, so that a full disk still takes them


class AsideFiles:
    def __init__(self, spool: str | None, most: int):
        """`spool`: the path of the live spool, or None for one in memory. `most`: the highest number that is used."""
        self.spool, self.most = spool, most
        self.path = f"{spool}.aside" if spool else None
        self._sets: dict[int, dict] = {}  # number -> {"age": s, "seen": clock, "file": [..], "journal": [..]}
        self._last: float | None = None  # monotonic time of this process's last look
        self._next = 0.0
        self._said: set[str] = set()
        if self.path:
            self._read()

    def name(self, n: int) -> str:
        return f"{self.spool}.damaged-{n}"

    def forget(self, name: str) -> None:
        """A set has just been given this name: what was counted for an earlier one is not its age."""
        for n in [n for n in self._sets if self.name(n) == name]:
            del self._sets[n]

    def check(self, *, now: bool = False) -> None:
        """Call often: it looks once an hour, or at once if `now`."""
        if not self.path:
            return
        mono = time.monotonic()
        if not now and mono < self._next:
            return
        self._next = mono + EVERY_S
        try:
            self._look(mono)
        except Exception as exc:  # noqa: BLE001 - this must never stop the node
            self._say("look", "the damaged spools cannot be looked at (%s): none is deleted", type(exc).__name__)

    def _look(self, mono: float) -> None:
        clock = time.time()
        ran = None if self._last is None else max(mono - self._last, 0.0)
        for n in range(1, self.most + 1):
            name = self.name(n)
            try:
                if os.path.lexists(name + "-part"):  # its journal has yet to follow (spool.py)
                    continue
                file, journal = _stat(name), _stat(name + "-wal")
            except OSError as exc:
                self._say(name, "a damaged spool cannot be looked at (%s) and is not deleted: %s",
                          type(exc).__name__, name)
                continue
            if file is None and journal is None:
                if n in self._sets and self._index_left(name):
                    continue  # tried again at the next look
                self._sets.pop(n, None)
                continue
            if any(s is not None and not stat.S_ISREG(s.st_mode) for s in (file, journal)):
                self._say(name, "not a plain file, so it is left alone and not deleted: %s", name)
                continue
            seen = {"file": _mark(file), "journal": _mark(journal)}
            old = self._sets.get(n)
            key = "file" if file is not None else "journal"  # a journal that was left behind is the same set
            if old is None or old[key] != seen[key]:
                self._sets[n] = {"age": 0.0, "seen": clock, **seen}
            else:
                passed = ran if ran is not None else min(max(clock - old["seen"], 0.0), GAP_S)
                old["age"], old["seen"] = old["age"] + passed, clock
            if self._sets[n]["age"] >= KEEP_S:
                self._delete(n, name)
        self._last = mono
        self._write()

    def _index_left(self, name: str) -> bool:
        """An index that could not go with its set holds no event, but keeps the number taken: it is deleted later."""
        try:
            os.unlink(name + "-shm")
        except FileNotFoundError:
            pass
        except OSError:
            return True
        return False

    def _delete(self, n: int, name: str) -> None:
        failed = None
        for suffix in ("-shm", "-wal", ""):  # each is tried: what can go, goes
            try:
                os.unlink(name + suffix)  # a link would be removed, never what it points to
            except FileNotFoundError:
                pass
            except OSError as exc:
                failed = type(exc).__name__
        if failed:
            self._say(name, "a damaged spool is older than 30 days and cannot be deleted (%s), and is tried again "
                      "every hour: %s", failed, name)
            return
        del self._sets[n]
        self._said.discard(name)
        log.warning("a damaged spool was deleted 30 days after it was set aside, with what it had not delivered: %s",
                    name)

    def _say(self, about: str, text: str, *args) -> None:
        if about not in self._said:  # once for each file, not every hour
            self._said.add(about)
            log.warning(text, *args)

    def _read(self) -> None:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                body = os.read(fd, SIZE)
            finally:
                os.close(fd)
            sets = {}
            for n, kept in json.loads(body).items():
                age, seen = float(kept["age"]), float(kept["seen"])
                if not (0.0 <= age <= 1e12 and 0.0 <= seen <= 1e12):  # also refuses NaN
                    raise ValueError("not a time")
                sets[int(n)] = {"age": age, "seen": seen, "file": kept["file"], "journal": kept["journal"]}
            self._sets = sets
        except FileNotFoundError:
            pass
        except (OSError, ValueError, OverflowError, KeyError, TypeError, AttributeError, RecursionError):
            log.warning("the ages of the damaged spools cannot be read: they are counted from nothing again")

    def _write(self) -> None:
        body = json.dumps(self._sets, separators=(",", ":")).encode()
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                if os.pwrite(fd, body.ljust(SIZE), 0) != SIZE:
                    raise OSError("only a part was written")
            finally:
                os.close(fd)
            self._said.discard("write")
        except OSError as exc:
            self._say("write", "the ages of the damaged spools cannot be kept (%s): they are deleted later after "
                      "a restart", type(exc).__name__)


def _stat(path: str) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _mark(s: os.stat_result | None) -> list[int] | None:
    """What tells one file from another that later gets its name."""
    return None if s is None else [s.st_size, s.st_mtime_ns]  # not the inode: some file systems renumber
