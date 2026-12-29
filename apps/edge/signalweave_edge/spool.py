"""Durable SQLite spool: at-least-once delivery with offline buffering.

A row is finished (`sent=1`) when the transport accepts it or, in acknowledgement mode, only when
core confirms it stored the event; until then it is re-published every `retry_after` seconds.
Finishing a row erases its content: the node keeps only the id and what core answered, so a stolen edge
device holds just what it has not yet delivered.

A file that fails never stops the node (ADR-0025). No method here raises for a fault of the disk or the file:

* Full, or not writable for another reason: new events are held in memory, at most `hold_max` of them and `hold_bytes`
  in total. Over that the oldest is dropped and counted. They are published from memory meanwhile, so the node is not
  silent, and written to the file as soon as it takes writes again (tried every `RETRY_S`). What was published or
  finished meanwhile is remembered in memory too (`_late`), or the same rows would be sent again on every flush.
* Damaged: the file and its journal get a new name, `<spool>.damaged-<n>` with mode 0600, and a new file is started.
  Nothing is overwritten, and the node deletes such a file only 30 days later (`aside.py`). A row that cannot be what
  this node wrote counts as damage too, because the rows behind it would wait for ever.
* Not readable, though SQLite does not call it damaged: events stay in memory until every waiting row can be read again.
  Moving them into a file that cannot be read would lose them without a word.

Waiting rows go out in this order: those never published, oldest first, then those tried longest ago. So rows that
core keeps deferring (a timestamp ahead of its clock) take their turn and do not stand in front of newer ones.

Held events have negative numbers where rows of the file have positive ones.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any, Iterable

from signalweave_events import Event

from .aside import AsideFiles
from .losses import LossRecord

log = logging.getLogger("signalweave.edge")
OUTCOMES = ("accepted", "duplicate", "rejected")  # what core's acknowledgement can say; anything else is "other"
FAULT_TEXT = {"full": "there is no space left for the spool", "unwritable": "the spool cannot be written",
              "damaged": "the spool is damaged and cannot be set aside"}
SQLITE_ERROR, SQLITE_CORRUPT, SQLITE_FULL, SQLITE_NOTADB = 1, 11, 13, 26
PART = "-part"  # at the end of the name of a damaged file whose journal has yet to follow it
WAL_HEADER = 32  # bytes: a journal that is no longer than this holds no event


class Damaged(sqlite3.DatabaseError):
    """Damage that SQLite itself does not report."""


def _is_damage(exc: sqlite3.DatabaseError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if code is None:  # raised by Python and not by SQLite: a text that is not UTF-8 any more
        return isinstance(exc, Damaged) or "decode to UTF-8" in str(exc)
    # SQLITE_ERROR: the statements here are fixed and right for a spool, so the file is not one any more
    return code & 0xff in (SQLITE_ERROR, SQLITE_CORRUPT, SQLITE_NOTADB)


def _checked(seq: Any, event_id: Any, payload: Any) -> tuple[int, str]:
    """A row as the node hands it on, if it is one that `enqueue` wrote. Anything else would never be confirmed."""
    try:
        if seq > 0 and isinstance(payload, str) and json.loads(payload)["event_id"] == event_id:
            return seq, payload
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    raise Damaged("a waiting row is not an event of this node")


def _size(path: str) -> int:
    try:
        return os.stat(path).st_size
    except OSError:
        return 0


class Spool:
    KEEP_FINISHED = 10_000  # ids only, so a re-enqueued event is still recognised
    CHECKPOINT_S = 600.0
    RETRY_S = 5.0  # between tries to write a file that failed
    MAX_ASIDE = 10  # damaged files kept; a disk that damages more is not given another file to damage
    MOVE_BATCH = 200

    def __init__(self, path: str = ":memory:", max_rows: int = 100_000, *, hold_max: int = 5_000,
                 hold_bytes: int = 16_000_000):
        self.path, self.max_rows = path, max_rows
        self.hold_max, self.hold_bytes = hold_max, hold_bytes
        self.db: sqlite3.Connection | None = None
        self.fault: str | None = None  # a key of FAULT_TEXT while the file takes no writes
        self.evicted = 0  # undelivered rows dropped from a file at `max_rows`, since the process started
        self.dropped = 0  # events dropped from memory, since the process started
        self.set_aside = 0  # damaged files set aside, since the process started
        self.losses = LossRecord(None if path == ":memory:" else f"{path}.losses")  # both, since the install
        self._held: OrderedDict[int, list] = OrderedDict()  # -n -> [event id, payload, published_at, again]
        self._held_ids: dict[str, int] = {}
        self._held_size = self._held_count = 0
        self._late: dict[int, list] = {}  # row -> [published_at, done, outcome], not written to the file yet
        self._done_to = 0  # every unfinished row up to this one is done in `_late`: `pending` starts after it
        self._rows = 0
        self._retry_at = 0.0
        self._unread = False  # reading failed: nothing is written until all that waits can be read again
        self._finished_since_trim = 0
        self._checkpointed = time.monotonic()
        self.aside = AsideFiles(None if path == ":memory:" else path, self.MAX_ASIDE)  # deleted after 30 days
        self._try(self._open)
        self._read(self._read_all)  # now, and not when the network is back: new events would go into a bad file
        self.aside.check(now=True)

    # -- the file ----------------------------------------------------------------------------------------
    def _open(self) -> None:
        if self.path != ":memory:" and self._unfinished():
            raise Damaged("a damaged file was not completely set aside")  # `_rename_damaged` goes on with it
        if self.path != ":memory:" and not _size(self.path) and _size(f"{self.path}-wal") > WAL_HEADER:
            raise Damaged("the file is empty and its journal is not")  # SQLite would delete the journal
        self.db = sqlite3.connect(self.path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS spool ("
            " seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL,"
            " payload TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0, published_at REAL,"
            " outcome TEXT)")
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(spool)")}
        for column, kind in (("published_at", "REAL"), ("outcome", "TEXT")):  # spools of earlier versions
            if column not in columns:
                self.db.execute(f"ALTER TABLE spool ADD COLUMN {column} {kind}")
        self.db.execute("CREATE INDEX IF NOT EXISTS ix_spool_sent ON spool(sent, seq)")
        self.db.execute("CREATE INDEX IF NOT EXISTS ix_spool_due ON spool(sent, published_at)")  # for `pending`
        (self._rows,) = self.db.execute("SELECT COUNT(*) FROM spool").fetchone()

    def _close(self, *, damaged: bool = False) -> None:
        db, self.db = self.db, None
        if db is not None:
            try:
                if damaged and hasattr(db, "setconfig"):  # Python 3.12: closing then leaves the journal alone
                    db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
                db.close()
            except sqlite3.Error:
                pass

    def _try(self, work: Callable[[], Any]) -> tuple[bool, Any]:
        """(done, result) of `work` on the file. A fault of the file is dealt with here and never raised: a damaged
        file is replaced and the work done once more on the new one. Any other error is a bug, and is raised."""
        for _ in range(2):
            rows, opening = self._rows, self.db is None
            try:
                if opening and work != self._open:
                    self._open()
                return True, work()
            except sqlite3.DatabaseError as exc:
                code = getattr(exc, "sqlite_errorcode", None)
                damaged = _is_damage(exc)
                if not damaged and not isinstance(exc, (sqlite3.OperationalError, sqlite3.InternalError)):
                    raise
                self._rows = rows
                try:
                    self.db.rollback()
                except (sqlite3.Error, AttributeError):
                    pass
                if not damaged:
                    if opening:  # half open: start again at the next try
                        self._close()
                    self._failed("full" if code is not None and code & 0xff == SQLITE_FULL else "unwritable")
                    return False, None
                if not self._put_aside():
                    self._failed("damaged")
                    return False, None
        self._failed("damaged")
        return False, None

    def _failed(self, fault: str) -> None:
        self._retry_at = time.monotonic() + self.RETRY_S
        if fault != self.fault:  # say it when it changes, not on every try
            self.fault = fault
            log.warning("%s: new events are held in memory, at most %d, and lost if this process ends",
                        FAULT_TEXT[fault], self.hold_max)

    def _put_aside(self) -> bool:
        """Give a damaged file and its journal a new name. False if that cannot be done: it is then tried again.
        The files are renamed before the connection is closed, because closing deletes the journal by its name."""
        try:
            return self._rename_damaged()
        finally:
            self._close(damaged=True)
            self._late.clear()  # about rows of that file
            self._done_to = self._rows = 0
            self._unread = False

    def _unfinished(self) -> str | None:
        """The new name of a damaged file that was not completely set aside, by a rename that failed or a process that
        was killed."""
        return next((name for name in self._aside_names() if os.path.lexists(name + PART)), None)

    def _aside_names(self) -> list[str]:
        return [f"{self.path}.damaged-{n}" for n in range(1, self.MAX_ASIDE + 1)]

    def _reserve(self) -> str | None:
        """A name of which nothing exists yet. An empty `-shm` takes it at once, because an older version does not know
        `PART` and would take the same one. Left alone by a kill, that file means nothing, and the name is free."""
        for name in self._aside_names():
            if not any(os.path.lexists(name + p) for p in ("", "-wal", PART)) and not _size(f"{name}-shm"):
                try:
                    os.close(os.open(f"{name}-shm", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
                except OSError:  # only that protection is missing: no rename here replaces a file of another set
                    pass
                return name
        return None

    def _rename_damaged(self) -> bool:
        """The file and its journal stay a pair. The file without its journal can look whole, and the events that are
        only in the journal would be gone without a word. So the file goes first, under a name that says that its
        journal is still to come (`PART`), and gets its last name when that is there. As long as that name exists no new
        file is started (`_open`), so a journal without a file belongs to it for certain."""
        if self.path == ":memory:":
            return True
        there = [p for p in ("-wal", "-shm") if os.path.lexists(self.path + p)]
        begun = self._unfinished()
        # an older version may have given the number to another spool: then the whole set gets a new one
        name = begun if begun and not os.path.lexists(begun) else self._reserve()
        if name is None:
            return False
        if begun:  # a file that is there again was started by an older version
            there = [p for p in there if not os.path.lexists(self.path) and not _size(name + p)]
        file, counted = not begun and os.path.lexists(self.path), False
        try:
            if begun and begun != name:  # first, and in one step: a kill leaves either number, never two halves
                os.rename(begun + PART, name + PART)
            for p in [""] * file + there:
                os.chmod(self.path + p, 0o600)
            if not begun:  # before the first rename: no file may be set aside that nobody hears of
                self.losses.add(damaged=1)
                counted = True
            if file:
                os.rename(self.path, name + PART)
            for p in there:
                try:
                    os.rename(self.path + p, name + p)
                except OSError:
                    if p != "-shm":  # that one holds no events, and SQLite makes it again
                        raise
            if begun or file:
                os.rename(name + PART, name)
        except OSError as exc:
            log.warning("the damaged spool cannot be set aside: %s", type(exc).__name__)
            if counted and not os.path.lexists(name + PART):  # nothing has been moved
                self.losses.add(damaged=-1)
            return False
        self.set_aside += 1  # done: nothing after this may fail it
        if not _size(f"{name}-shm"):  # from `_reserve`; harmless if it stays
            with contextlib.suppress(OSError):
                os.unlink(f"{name}-shm")
        log.warning("the spool was damaged and is kept as %s for 30 days, then deleted: what it had not delivered "
                    "stays there until then", name)
        self.aside.forget(name)
        self.aside.check(now=True)  # its 30 days begin here
        return True

    def _ready(self) -> bool:
        """May the file be written now? A file that failed is tried again every `RETRY_S`, by writing to it what
        waits in memory."""
        self.losses.retry()
        self.aside.check()  # before `_recover`: a deletion can free the name that it waits for
        if self.fault and time.monotonic() >= self._retry_at:
            self._recover()
        return self.fault is None

    def _recover(self) -> None:
        ok = True
        if self._unread or self.db is None:
            ok, _ = self._try(self._read_all)
        if ok and self._late:
            ok, _ = self._try(self._write_late)
        while ok and self._held:
            ok, _ = self._try(self._write_held)
        if ok:  # writing nothing would prove nothing
            ok, _ = self._try(self._probe)
        if ok:
            self.fault = None
            log.warning("the spool can be written again")

    def _read_all(self) -> None:
        """Look at the whole file. About a second for a full one of 100,000 events."""
        if self.db.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",):
            raise Damaged("the check of the file failed")
        for row in self.db.execute("SELECT seq, event_id, payload FROM spool WHERE sent=0"):
            _checked(*row)
        self._unread = False

    def _probe(self) -> None:
        self.db.execute("INSERT INTO spool(event_id, payload, sent) VALUES ('probe', ?, 1)", ("0" * 8192,))
        self.db.execute("DELETE FROM spool WHERE event_id='probe'")
        self.db.commit()

    def _write_late(self) -> None:
        self.db.executemany("UPDATE spool SET published_at=COALESCE(?, published_at) WHERE seq=?",
                            [(at, seq) for seq, (at, done, _) in self._late.items() if not done])
        self.db.executemany("UPDATE spool SET sent=1, payload='', outcome=? WHERE seq=?",
                            [(outcome, seq) for seq, (_, done, outcome) in self._late.items() if done])
        self.db.commit()
        self._late.clear()
        self._done_to = 0

    def _write_held(self) -> None:
        batch = list(self._held.items())[:self.MOVE_BATCH]
        self._insert([tuple(row) for _, row in batch])
        for token, _ in batch:
            self._release(token)

    def _insert(self, rows: list[tuple[str, str, float | None, bool]]) -> None:
        for *row, again in rows:
            if again:  # the finished row makes way; one that still waits is left as it is
                self._rows -= self.db.execute("DELETE FROM spool WHERE event_id=? AND sent=1", (row[0],)).rowcount
            self._rows += self.db.execute(
                "INSERT OR IGNORE INTO spool(event_id, payload, published_at) VALUES (?, ?, ?)", row).rowcount
        lost = self._evict() if self._rows > self.max_rows else 0
        self.db.commit()
        self.evicted += lost  # only now: a failed commit has evicted nothing
        self.losses.add(lost=lost)

    def _evict(self) -> int:
        # Drop oldest *finished* rows first, then oldest unfinished (counted: data loss is visible).
        over = self._rows - self.max_rows
        done = self.db.execute("DELETE FROM spool WHERE seq IN (SELECT seq FROM spool WHERE sent=1 "
                               "ORDER BY seq LIMIT ?)", (over,)).rowcount
        lost = 0
        if over > done:
            lost = self.db.execute("DELETE FROM spool WHERE seq IN (SELECT seq FROM spool "
                                   "ORDER BY seq LIMIT ?)", (over - done,)).rowcount
        self._rows -= done + lost
        return lost

    # -- memory ------------------------------------------------------------------------------------------
    def _hold(self, event_id: str, payload: str, again: bool) -> None:
        if event_id in self._held_ids:
            return
        self._held_count += 1
        token = -self._held_count
        self._held[token] = [event_id, payload, None, again]
        self._held_ids[event_id] = token
        self._held_size += len(payload)
        lost = 0
        while len(self._held) > self.hold_max or (self._held_size > self.hold_bytes and len(self._held) > 1):
            self._release(next(iter(self._held)))
            lost += 1
        self.dropped += lost
        self.losses.add(lost=lost)

    def _release(self, token: int) -> bool:
        row = self._held.pop(token, None)
        if row is None:
            return False
        del self._held_ids[row[0]]
        self._held_size -= len(row[1])
        return True

    @property
    def held(self) -> int:
        """Events that are in memory only."""
        return len(self._held)

    def state(self) -> str:
        """One fixed word for the node's own report: the fault now, else "damaged" if a file was set aside since the
        process started, else "ok"."""
        return self.fault or ("damaged" if self.set_aside else "ok")

    def finish(self) -> None:
        """The process is about to end: try the file once more, and count what is then still in memory as lost."""
        if not self._held:
            return
        self._retry_at = 0.0
        if not self._ready():
            lost = len(self._held)
            log.warning("%d events were in memory only and are lost with this process", lost)
            self._held.clear()
            self._held_ids.clear()
            self._held_size = 0
            self.dropped += lost
            self.losses.add(lost=lost)

    # -- what the node calls -----------------------------------------------------------------------------
    def enqueue(self, e: Event, *, again: bool = False) -> None:
        """An id that is known already is ignored. `again`: send it once more although it is finished, for what core
        may no longer have (a withdrawal notice, the answer to a command it repeats)."""
        row = (e.event_id, json.dumps(e.to_dict(), separators=(",", ":")))
        if not (self._ready() and self._try(lambda: self._insert([(*row, None, again)]))[0]):
            self._hold(*row, again)

    def pending(self, limit: int = 500, retry_after: float = 0.0) -> Iterable[tuple[int, str]]:
        early, late = time.time() - retry_after, time.time() + 5  # later than `late`: the clock stepped back

        def due(at: float | None) -> bool:
            return not isinstance(at, (int, float)) or at <= early or at > late

        def turn(at: float | None) -> float:  # never published goes first, and so does a time that cannot be right
            return at if isinstance(at, (int, float)) and at <= late else float("-inf")

        def read() -> list[tuple[float, int, str]]:
            if not self._late:
                out: list[tuple[float, int, str]] = []
                # one query for each group, each in the order of an index: nothing sorts the whole backlog
                for where, order, args in (("published_at IS NULL", "seq", ()),
                                           ("published_at>?", "published_at, seq", (late,)),
                                           ("published_at<=?", "published_at, seq", (early,))):
                    if len(out) >= limit:
                        break
                    out += [(turn(at), *_checked(seq, event_id, payload)) for seq, event_id, payload, at in
                            self.db.execute(
                                "SELECT seq, event_id, payload, published_at FROM spool WHERE sent=0 AND "
                                f"{where} ORDER BY {order} LIMIT ?", (*args, limit - len(out))).fetchall()]
                return out
            fresh, tried, leading = [], [], True
            cursor = self.db.execute("SELECT seq, event_id, payload, published_at FROM spool WHERE sent=0 AND seq>?"
                                     " ORDER BY seq", (self._done_to,))
            for seq, event_id, payload, at in cursor:
                published, done, _ = self._late.get(seq, (None, False, None))
                if done:
                    if leading:
                        self._done_to = seq
                    continue
                leading = False
                if due(at := published or at):
                    key = turn(at)
                    (fresh if key == float("-inf") else tried).append((key, *_checked(seq, event_id, payload)))
                    if len(fresh) >= limit:
                        break
            cursor.close()  # an open read would keep the journal from being reused
            return (fresh + sorted(tried))[:limit]

        rows = self._read(read) or []
        rows += [(turn(at), token, payload) for token, (_, payload, at, _) in self._held.items() if due(at)]
        rows.sort(key=lambda r: r[0])  # stable: the file before memory, each in its own order
        return [(seq, payload) for _, seq, payload in rows[:limit]]

    def _read(self, work: Callable[[], Any]) -> Any:
        """The result of a read, or None if the file cannot be read."""
        if self.db is None:
            return None
        ok, result = self._try(work)
        self._unread |= not ok
        return result

    def mark_published(self, seq: int) -> None:
        self.mark_published_many([seq])

    def mark_published_many(self, seqs: Iterable[int]) -> None:
        now, rows = time.time(), []
        for seq in seqs:
            if seq > 0:
                rows.append((now, seq))
            elif seq in self._held:  # else it has moved to the file meanwhile, and is published once more
                self._held[seq][2] = now

        def write() -> None:  # one transaction
            self.db.executemany("UPDATE spool SET published_at=? WHERE seq=?", rows)
            self.db.commit()

        if rows and not (self._ready() and self._try(write)[0]):
            for _, seq in rows:
                self._late.setdefault(seq, [None, False, None])[0] = now

    def mark_sent(self, seq: int) -> None:
        if seq < 0:
            self._release(seq)
            return

        def write() -> None:
            self.db.execute("UPDATE spool SET sent=1, payload='' WHERE seq=?", (seq,))
            self._after_finishing(1)

        if not (self._ready() and self._try(write)[0]):
            self._late[seq] = [None, True, None]
        self._checkpoint()

    def confirm(self, acks: Iterable[str | tuple[str, str | None]]) -> int:
        """Finish what core has answered: event ids, or (event id, outcome). The first answer is kept, so a row
        says whether core stored the event, had it already, or refused it."""
        rows, n = [], 0
        for ack in acks:
            event_id, outcome = (ack, None) if isinstance(ack, str) else ack
            if event_id in self._held_ids:
                n += self._release(self._held_ids[event_id])
            else:
                rows.append((outcome if outcome is None or outcome in OUTCOMES else "other", event_id))

        def write() -> int:
            done = self.db.executemany("UPDATE spool SET sent=1, payload='', outcome=? WHERE event_id=? AND sent=0",
                                       rows).rowcount
            self._after_finishing(done)
            return max(done, 0)  # -1 for no rows at all

        def remember() -> int:
            done = 0
            for outcome, event_id in rows:
                row = self.db.execute("SELECT seq FROM spool WHERE event_id=? AND sent=0", (event_id,)).fetchone()
                if row and not self._late.get(row[0], (None, False))[1]:
                    self._late[row[0]] = [None, True, outcome]
                    done += 1
            return done

        ok, done = self._try(write) if self._ready() else (False, 0)
        if not ok and self.db is not None:
            _, done = self._try(remember)
        self._checkpoint()
        return n + (done or 0)

    def _after_finishing(self, n: int) -> None:
        self._finished_since_trim += max(n, 0)
        if self._finished_since_trim >= 500:
            self._finished_since_trim = 0
            self._rows -= self.db.execute(
                "DELETE FROM spool WHERE sent=1 AND seq <= (SELECT seq FROM spool WHERE sent=1 "
                "ORDER BY seq DESC LIMIT 1 OFFSET ?)", (self.KEEP_FINISHED,)).rowcount
        self.db.commit()

    def _checkpoint(self) -> None:
        """Apart from the write before it: that one is committed whatever becomes of this."""
        if not self.fault and time.monotonic() - self._checkpointed >= self.CHECKPOINT_S:
            self._checkpointed = time.monotonic()
            self._try(lambda: self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())

    def backlog(self) -> int:
        def count() -> int:
            return self.db.execute("SELECT COUNT(*) FROM spool WHERE sent=0").fetchone()[0]

        waiting = self._read(count) or 0
        return max(0, waiting - sum(done for _, done, _ in self._late.values())) + len(self._held)
