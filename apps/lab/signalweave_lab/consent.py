"""Enrollment and consent records for lab participants and their authorised test devices.
Stored only in the lab database. Withdrawal deletes the participant's data."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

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
                        (ref, consent_version, ",".join(purposes), now.isoformat(),
                         (now + timedelta(days=days)).isoformat()))
        self.db.commit()

    def permitted(self, ref: str, purpose: str, now: datetime | None = None) -> bool:
        row = self.db.execute("SELECT purposes, expires_at FROM participants WHERE ref=?", (ref,)).fetchone()
        now = now or datetime.now(timezone.utc)
        return bool(row) and purpose in row[0].split(",") and now < datetime.fromisoformat(row[1])

    def record(self, ref: str, purpose: str, kind: str, value: str, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        if not self.permitted(ref, purpose, now):
            raise PermissionError("no current consent for this purpose")
        self.db.execute("INSERT INTO observations VALUES (?,?,?,?)", (ref, now.isoformat(), kind, value))
        self.db.commit()

    def export(self, ref: str) -> list[tuple[str, str, str]]:
        return self.db.execute("SELECT at, kind, value FROM observations WHERE ref=? ORDER BY at",
                               (ref,)).fetchall()

    def withdraw(self, ref: str) -> None:
        self.db.execute("DELETE FROM participants WHERE ref=?", (ref,))
        self.db.commit()

    def purge_expired(self, now: datetime | None = None) -> int:
        now = now or datetime.now(timezone.utc)
        n = self.db.execute("DELETE FROM participants WHERE expires_at<=?", (now.isoformat(),)).rowcount
        self.db.commit()
        return n
