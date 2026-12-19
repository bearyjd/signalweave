"""Enrollment and consent records for lab participants and their authorised test devices.
Stored only in the lab database. Withdrawal deletes the participant's data."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from signalweave_events import format_ts, parse_ts

PURPOSES = ("address-randomisation", "identifier-stability", "collision-spoofing")


class ConsentStore:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(
            "CREATE TABLE IF NOT EXISTS participants (ref TEXT PRIMARY KEY, consent_version TEXT NOT NULL,"
            " purposes TEXT NOT NULL, consented_at TEXT NOT NULL, expires_at TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS observations (ref TEXT NOT NULL REFERENCES participants(ref)"
            " ON DELETE CASCADE, at TEXT NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL);")

    def enroll(self, ref: str, purposes: list[str], *, consent_version: str, days: int = 90,
               now: datetime | None = None) -> None:
        if not purposes or set(purposes) - set(PURPOSES):
            raise ValueError(f"purposes must be chosen from {PURPOSES}")
        if not consent_version or not 1 <= days <= 365:
            raise ValueError("a consent text version and a duration of 1..365 days are required")
        now = now or datetime.now(timezone.utc)
        self.db.execute("INSERT INTO participants VALUES (?,?,?,?,?)",
                        (ref, consent_version, ",".join(purposes), format_ts(now),
                         format_ts(now + timedelta(days=days))))
        self.db.commit()

    def permitted(self, ref: str, purpose: str, now: datetime | None = None) -> bool:
        row = self.db.execute("SELECT purposes, expires_at FROM participants WHERE ref=?", (ref,)).fetchone()
        now = now or datetime.now(timezone.utc)
        return bool(row) and purpose in row[0].split(",") and now < parse_ts(row[1])

    def record(self, ref: str, purpose: str, kind: str, value: str, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        if not self.permitted(ref, purpose, now):
            raise PermissionError("no current consent for this purpose")
        self.db.execute("INSERT INTO observations VALUES (?,?,?,?)", (ref, format_ts(now), kind, value))
        self.db.commit()

    def export(self, ref: str) -> list[tuple[str, str, str]]:
        rows = self.db.execute("SELECT at, kind, value FROM observations WHERE ref=?", (ref,)).fetchall()
        return sorted(rows, key=lambda r: parse_ts(r[0]))  # by instant: the text of a time does not sort as one

    def withdraw(self, ref: str) -> None:
        self.db.execute("DELETE FROM participants WHERE ref=?", (ref,))
        self.db.commit()

    def purge_expired(self, now: datetime | None = None) -> int:
        now = now or datetime.now(timezone.utc)
        # by instant, in Python: the stored text may be in any form (older rows have an offset, not Z) and `now`
        # in any zone, and text of times does not sort as times
        gone = [(r,) for r, ends in self.db.execute("SELECT ref, expires_at FROM participants").fetchall()
                if parse_ts(ends) <= now]
        self.db.executemany("DELETE FROM participants WHERE ref=?", gone)
        n = len(gone)
        self.db.commit()
        return n
