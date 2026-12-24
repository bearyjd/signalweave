"""Local accounts, sessions and login throttling. No external identity provider."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import time

ROLES = ("viewer", "operator", "admin")  # each includes the ones before it
SESSION_S = 12 * 3600
MAX_FAILURES, LOCKOUT_S = 5, 300
MAX_FAILURES_PER_IP = 20  # bounds guessing across names, and the audit rows it can create
MIN_PASSWORD = 12


def _name_key(ip: str, name: str) -> str:
    """The throttle's key for one name from one address. The name is hashed: people type passwords into that box,
    and the table must not keep what was typed (the audit log leaves a failed name out for the same reason)."""
    return f"{ip}\0{hashlib.sha256(name.encode(errors='replace')).hexdigest()}"


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)


class AuthStore:
    def __init__(self, path: str):
        self.path = path
        with self._db() as db:
            db.executescript(
                "CREATE TABLE IF NOT EXISTS users (name TEXT PRIMARY KEY, role TEXT NOT NULL,"
                " salt BLOB NOT NULL, hash BLOB NOT NULL);"
                "CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, name TEXT NOT NULL,"
                " expires REAL NOT NULL);"
                "CREATE TABLE IF NOT EXISTS failures (key TEXT NOT NULL, at REAL NOT NULL);"
                # tokens.py. New tables only: an older version has to go on with this file, and with one more column in
                # `users` it could not (ADR-0033)
                "CREATE TABLE IF NOT EXISTS tokens (id TEXT PRIMARY KEY, hash TEXT NOT NULL, name TEXT NOT NULL,"
                " view TEXT NOT NULL, events INTEGER NOT NULL, maker TEXT NOT NULL, maker_salt BLOB NOT NULL,"
                " made REAL NOT NULL, expires REAL NOT NULL, revoked REAL, used_at REAL, used_from TEXT);"
                "CREATE TABLE IF NOT EXISTS token_days (what TEXT NOT NULL, day TEXT NOT NULL, address TEXT NOT NULL,"
                " PRIMARY KEY (what, day, address));")

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def set_user(self, name: str, password: str, role: str) -> None:
        if role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}")
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"password must be at least {MIN_PASSWORD} characters")
        salt = os.urandom(16)
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO users VALUES (?,?,?,?)", (name, role, salt, _hash(password, salt)))
            db.execute("DELETE FROM sessions WHERE name=?", (name,))  # credential change ends sessions

    def delete_user(self, name: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM users WHERE name=?", (name,))
            db.execute("DELETE FROM sessions WHERE name=?", (name,))
            db.execute("DELETE FROM tokens WHERE maker=?", (name,))

    def attempt(self, ip: str, name: str) -> bool:
        """Count a login attempt; False if this caller is over a limit. Recorded before the password is
        checked, in one transaction, so parallel guesses cannot all slip under the limit."""
        db = self._db()
        db.isolation_level = None
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM failures WHERE at<?", (time.time() - LOCKOUT_S,))
            by_name = db.execute("SELECT COUNT(*) FROM failures WHERE key=?", (_name_key(ip, name),)).fetchone()[0]
            by_ip = db.execute("SELECT COUNT(*) FROM failures WHERE key=?", (ip,)).fetchone()[0]
            allowed = by_name < MAX_FAILURES and by_ip < MAX_FAILURES_PER_IP
            if allowed:
                now = time.time()
                db.executemany("INSERT INTO failures VALUES (?,?)", [(_name_key(ip, name), now), (ip, now)])
            db.execute("COMMIT")
            return allowed
        finally:
            db.close()

    def confirm(self, name: str, password: str, ip: str) -> bool:
        """Whether this is the account's password. Call attempt() first: the limit is shared with the login."""
        with self._db() as db:
            row = db.execute("SELECT salt, hash FROM users WHERE name=?", (name,)).fetchone()
        salt, expected = row if row else (b"\0" * 16, b"")  # same work for unknown users
        if not hmac.compare_digest(_hash(password, salt), expected):
            return False
        with self._db() as db:
            db.execute("DELETE FROM failures WHERE key=?", (_name_key(ip, name),))
            db.execute("DELETE FROM failures WHERE rowid=(SELECT rowid FROM failures WHERE key=? LIMIT 1)", (ip,))
        return True

    def login(self, name: str, password: str, ip: str) -> str | None:
        """Return a session token, or None. Call attempt() first."""
        if not self.confirm(name, password, ip):
            return None
        token = secrets.token_urlsafe(32)
        with self._db() as db:
            db.execute("DELETE FROM sessions WHERE expires<?", (time.time(),))
            db.execute("INSERT INTO sessions VALUES (?,?,?)",
                       (hashlib.sha256(token.encode()).hexdigest(), name, time.time() + SESSION_S))
        return token

    def session(self, token: str) -> tuple[str, str] | None:
        """(name, role) for a live session. Role is read fresh so demotion applies at once."""
        with self._db() as db:
            return db.execute(
                "SELECT u.name, u.role FROM sessions s JOIN users u ON u.name=s.name "
                "WHERE s.token_hash=? AND s.expires>?",
                (hashlib.sha256(token.encode()).hexdigest(), time.time())).fetchone()

    def logout(self, token: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),))

    def logout_everywhere(self, name: str) -> int:
        """End every session of this account, the one that asks included. Returns how many there were."""
        with self._db() as db:
            return db.execute("DELETE FROM sessions WHERE name=?", (name,)).rowcount
