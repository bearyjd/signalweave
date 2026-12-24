"""API tokens (ADR-0033, experimental): a tool of the site's own reads with one, and can do nothing else. The secret is
shown once. Only its SHA-256 is stored, which is enough for 256 random bits, and nothing here puts it in a message."""
from __future__ import annotations

import hashlib
import hmac
import math
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import datetime, timezone

from .auth import AuthStore

MARK = "swr_"
FORM = re.compile(r"(?i:bearer) +swr_([0-9a-f]{8})_([A-Za-z0-9_-]{43})")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")
VIEWS = ("viewer", "operator")  # never admin
DAYS = (7, 30, 90, 365)
MAX_LIVE = 20
KEPT_S = 30 * 86400  # one that is over stays in the list so long, to explain why a tool stopped
PER_MINUTE = 60
ADDRESSES = 5  # a day, for which the audit log gets a record
# a token ends with its maker's password, role or account: set_user makes a new salt each time, in older versions too
STATE = ("CASE WHEN t.revoked IS NOT NULL THEN 'revoked' WHEN t.expires<=? THEN 'ended' WHEN u.name IS NULL THEN "
         "'maker_changed' ELSE 'active' END")
MADE_BY = "tokens t LEFT JOIN users u ON u.name=t.maker AND u.role='admin' AND u.salt=t.maker_salt"


class Refused(ValueError):
    """The message is a fixed text, fit to show."""


def carried(headers) -> str | None:
    """What a request has in place of a token, if it has something like one. Only the header is looked at: an address
    ends up in histories and logs."""
    given = ", ".join(headers.getlist("authorization"))
    return given if MARK in given else None


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class Tokens:
    def __init__(self, auth: AuthStore):
        self._db = auth._db
        self._lock = threading.Lock()
        self._asked: dict[str, list[float]] = {}  # id -> when it was used in the last minute
        self._noted: dict[str, float] = {}  # id -> when its last use was written down

    def maker(self, name: str) -> tuple[str, bytes] | None:
        """The admin a token will hang on, as of now. Ask before the password is checked: if it is changed meanwhile,
        `make` refuses."""
        with self._db() as db:
            return db.execute("SELECT name, salt FROM users WHERE name=? AND role='admin'", (name,)).fetchone()

    def make(self, name: str, view: str, events: bool, days: int, maker: tuple[str, bytes] | None,
             record: Callable[[str], None]) -> dict:
        """The new token, whole, for the only time. `record` writes the audit record; if it fails there is no token."""
        now, token_id, secret = time.time(), secrets.token_hex(4), secrets.token_urlsafe(32)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM tokens WHERE COALESCE(revoked, expires)<?", (now - KEPT_S,))
            if not maker or not db.execute("SELECT 1 FROM users WHERE name=? AND salt=? AND role='admin'",
                                           maker).fetchone():
                raise Refused("your account was changed meanwhile; sign in again")
            live = [n for n, state in db.execute(f"SELECT t.name, {STATE} FROM {MADE_BY}", (now,)) if state == "active"]
            if name in live:
                raise Refused("there is a token with this name already")
            if len(live) >= MAX_LIVE:
                raise Refused(f"there can be {MAX_LIVE} tokens; revoke one first")
            record(token_id)
            db.execute("INSERT INTO tokens (id, hash, name, view, events, maker, maker_salt, made, expires) "
                       "VALUES (?,?,?,?,?,?,?,?,?)",
                       (token_id, _hash(secret), name, view, int(events), *maker, now, now + days * 86400))
        return {"id": token_id, "token": f"{MARK}{token_id}_{secret}"}

    def check(self, header: str) -> tuple[dict | None, dict]:
        """(the token, {}) if it is good, else (None, what the audit log may be told of it)."""
        if m := FORM.fullmatch(header):
            with self._db() as db:
                row = db.execute(f"SELECT t.hash, t.name, t.view, t.events, {STATE} FROM {MADE_BY} WHERE t.id=?",
                                 (time.time(), m[1])).fetchone()
            if row and (row[4] == "revoked" or hmac.compare_digest(row[0], _hash(m[2]))):  # revoking erased the hash
                if row[4] == "active":
                    return {"id": m[1], "name": row[1], "view": row[2], "events": bool(row[3])}, {}
                return None, {"id": m[1], "reason": row[4]}
        return None, {"reason": "unknown"}

    def wait(self, token_id: str) -> int:
        """Counts one request of a good token. 0, or after how many seconds it may ask again."""
        now = time.monotonic()
        with self._lock:
            asked = self._asked[token_id] = [at for at in self._asked.get(token_id, ()) if now - at < 60]
            if len(asked) >= PER_MINUTE:
                return math.ceil(60 - (now - asked[0]))
            asked.append(now)
            return 0

    def note_use(self, token_id: str, address: str) -> None:
        """For the list, once a minute. A store that cannot be written does not stop a tool from reading."""
        now = time.monotonic()
        with self._lock:
            if now - self._noted.get(token_id, -math.inf) < 60:
                return
            self._noted[token_id] = now
        with suppress(sqlite3.OperationalError), self._db() as db:
            db.execute("UPDATE tokens SET used_at=?, used_from=? WHERE id=?", (time.time(), address, token_id))

    def once_a_day(self, what: str, address: str, record: Callable[[], None]) -> None:
        """Calls `record` for the first `what` of a day (UTC) from an address, and for few addresses, so that a tool
        that asks every second does not fill the audit log. If it fails, the next request tries again."""
        today = datetime.now(timezone.utc).date().isoformat()
        with self._db() as db:
            def due() -> bool:
                seen = db.execute("SELECT address FROM token_days WHERE what=? AND day=?", (what, today)).fetchall()
                return (address,) not in seen and len(seen) < ADDRESSES
            if not due():
                return
            db.execute("BEGIN IMMEDIATE")
            if due():  # still, now that nobody else can write
                db.execute("DELETE FROM token_days WHERE day<>?", (today,))
                db.execute("INSERT INTO token_days VALUES (?,?,?)", (what, today, address))
                record()

    def listed(self) -> list[Mapping]:
        """Every token but its secret, the newest first."""
        now = time.time()
        with self._db() as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                "SELECT t.id, t.name, t.view, t.events, t.maker, t.made, t.expires, t.revoked, t.used_at, t.used_from,"
                f" {STATE} AS state FROM {MADE_BY} WHERE COALESCE(t.revoked, t.expires)>=? ORDER BY t.made DESC, t.id",
                (now, now - KEPT_S))]

    def revoke(self, token_id: str) -> str | None:
        """Its name if this ended it, "" if it was revoked before, None if there is none."""
        with self._db() as db:
            row = db.execute("SELECT name FROM tokens WHERE id=?", (token_id,)).fetchone()
            done = db.execute("UPDATE tokens SET revoked=?, hash='' WHERE id=? AND revoked IS NULL",
                              (time.time(), token_id)).rowcount
        return row and (row[0] if done else "")
