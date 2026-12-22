"""Durable SQLite spool: at-least-once delivery with offline buffering.

A row is finished (`sent=1`) when the transport accepts it or, in acknowledgement mode, only when
core confirms it stored the event; until then it is re-published every `retry_after` seconds.
Finishing a row erases its content: the node keeps only the id and what core answered, so a stolen edge
device holds just what it has not yet delivered.
"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Iterable

from signalweave_events import Event

OUTCOMES = ("accepted", "duplicate", "rejected")  # what core's acknowledgement can say; anything else is "other"


class Spool:
    KEEP_FINISHED = 10_000  # ids only, so a re-enqueued event is still recognised
    CHECKPOINT_S = 600.0

    def __init__(self, path: str = ":memory:", max_rows: int = 100_000):
        self.db = sqlite3.connect(path)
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
        self.max_rows = max_rows
        self.evicted = 0
        self._finished_since_trim = 0
        self._checkpointed = time.monotonic()
        (self._rows,) = self.db.execute("SELECT COUNT(*) FROM spool").fetchone()

    def enqueue(self, e: Event) -> None:
        self._rows += self.db.execute(
            "INSERT OR IGNORE INTO spool(event_id, payload) VALUES (?, ?)",
            (e.event_id, json.dumps(e.to_dict(), separators=(",", ":")))).rowcount
        if self._rows > self.max_rows:
            self._evict()
        self.db.commit()

    def _evict(self) -> None:
        # Drop oldest *finished* rows first, then oldest unfinished (counted: data loss is visible).
        over = self._rows - self.max_rows
        done = self.db.execute("DELETE FROM spool WHERE seq IN (SELECT seq FROM spool WHERE sent=1 "
                               "ORDER BY seq LIMIT ?)", (over,)).rowcount
        if over > done:
            lost = self.db.execute("DELETE FROM spool WHERE seq IN (SELECT seq FROM spool "
                                   "ORDER BY seq LIMIT ?)", (over - done,)).rowcount
            self.evicted += lost
            done += lost
        self._rows -= done

    def pending(self, limit: int = 500, retry_after: float = 0.0) -> Iterable[tuple[int, str]]:
        return self.db.execute(
            "SELECT seq, payload FROM spool WHERE sent=0 AND (published_at IS NULL OR published_at<=?"
            " OR published_at>?) ORDER BY seq LIMIT ?",  # the second case: the clock stepped back
            (time.time() - retry_after, time.time() + 5, limit)).fetchall()

    def mark_published(self, seq: int) -> None:
        self.db.execute("UPDATE spool SET published_at=? WHERE seq=?", (time.time(), seq))
        self.db.commit()

    def mark_published_many(self, seqs: Iterable[int]) -> None:
        now = time.time()
        rows = [(now, seq) for seq in seqs]
        if rows:  # one transaction
            self.db.executemany("UPDATE spool SET published_at=? WHERE seq=?", rows)
            self.db.commit()

    def mark_sent(self, seq: int) -> None:
        self.db.execute("UPDATE spool SET sent=1, payload='' WHERE seq=?", (seq,))
        self._after_finishing(1)

    def confirm(self, acks: Iterable[str | tuple[str, str | None]]) -> int:
        """Finish what core has answered: event ids, or (event id, outcome). The first answer is kept, so a row
        says whether core stored the event, had it already, or refused it."""
        rows = []
        for ack in acks:
            event_id, outcome = (ack, None) if isinstance(ack, str) else ack
            rows.append((outcome if outcome is None or outcome in OUTCOMES else "other", event_id))
        n = self.db.executemany("UPDATE spool SET sent=1, payload='', outcome=? WHERE event_id=? AND sent=0",
                                rows).rowcount
        self._after_finishing(n)
        return n

    def _after_finishing(self, n: int) -> None:
        self._finished_since_trim += max(n, 0)
        if self._finished_since_trim >= 500:
            self._finished_since_trim = 0
            self._rows -= self.db.execute(
                "DELETE FROM spool WHERE sent=1 AND seq <= (SELECT seq FROM spool WHERE sent=1 "
                "ORDER BY seq DESC LIMIT 1 OFFSET ?)", (self.KEEP_FINISHED,)).rowcount
        self.db.commit()
        if time.monotonic() - self._checkpointed >= self.CHECKPOINT_S:
            self._checkpointed = time.monotonic()
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def backlog(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM spool WHERE sent=0").fetchone()[0]
