"""API tokens (ADR-0033, experimental): a tool of the site's own reads with one, and can do nothing else. The secret is
shown once. Only its SHA-256 is stored, which is enough for 256 random bits, and nothing here puts it in a message.

A viewer's token can be limited to places (zones and lines) that are chosen when it is made, whatever account makes it.
The places are in a table of their own, and the hash of such a token is made in another way: without its rows, and in a
version that knows nothing of them, the secret fits no token. So neither can turn it into one that sees more."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from datetime import datetime, timezone

from .auth import EVERYWHERE, AuthStore

MARK = "swr_"
FORM = re.compile(r"(?i:bearer) +swr_([0-9a-f]{8})_([A-Za-z0-9_-]{43})")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")
VIEWS = ("viewer", "operator")  # never admin
DAYS = (7, 30, 90, 365)
MAX_LIVE = 20
KEPT_S = 30 * 86400  # one that is over stays in the list so long, to explain why a tool stopped
PER_MINUTE = 60
ADDRESSES = 5  # a day, for which the audit log gets a record
DAYS_KEPT = 3  # what was recorded on a day is remembered so much longer: the clock may be put back across midnight
UNTOLD = "revoked, not recorded:"  # with an id, in token_days: the audit log does not have this revocation yet
AHEAD_S = 300  # a token that seems to be made later than this from now was made with a wrong clock
TIDY_S = (300, 3600)  # from the start to the second look at what is past, and between any two after it
# a token ends with its maker's password, role or account: set_user makes a new salt each time, in older versions too
STATE = (f"CASE WHEN t.revoked IS NOT NULL THEN 'revoked' WHEN t.expires<=:now THEN 'ended' WHEN t.made>:now+{AHEAD_S} "
         "THEN 'ahead' WHEN u.name IS NULL THEN 'maker_changed' ELSE 'active' END")
MADE_BY = "tokens t LEFT JOIN users u ON u.name=t.maker AND u.role='admin' AND u.salt=t.maker_salt"
# the places of a token, read in the same statement as the token itself
GIVEN = "(SELECT json_group_array(json_array(p.node, p.sensor, p.place)) FROM token_places p WHERE p.id=t.id)"


class Refused(ValueError):
    """The message is a fixed text, fit to show."""


def carried(headers) -> str | None:
    """What a request has in place of a token, if it has something like one. Only the header is looked at: an address
    ends up in histories and logs."""
    given = ", ".join(headers.getlist("authorization"))
    return given if MARK in given else None


def _day(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).date().isoformat()


def _hash(secret: str, limited: bool = False) -> str:
    """`limited`: of a token that has places. The mark is not of the characters a secret can have (`FORM`)."""
    return hashlib.sha256((("limited:" if limited else "") + secret).encode()).hexdigest()


class Tokens:
    def __init__(self, auth: AuthStore):
        self._db = auth._db
        self._lock = threading.Lock()
        self._asked: dict[str, list[float]] = {}  # id -> when it was used in the last minute
        self._noted: dict[str, float] = {}  # id -> when its last use was written down
        self._slots: dict[str, threading.Lock] = {}  # what -> held while it is recorded, which may wait for core
        self._unmarked: set[tuple[str, str, str]] = set()  # recorded, but the accounts could not take the mark
        self._telling = threading.Lock()
        self._told: set[str] = set()  # recorded, but the accounts could not take that
        self._looked: float | None = None  # the clock at the last `tidy`

    def maker(self, name: str) -> tuple[str, bytes] | None:
        """The admin a token will hang on, as of now. Ask before the password is checked: if it is changed meanwhile,
        `make` refuses."""
        with self._db() as db:
            return db.execute("SELECT name, salt FROM users WHERE name=? AND role='admin'", (name,)).fetchone()

    @staticmethod
    def _room(db: sqlite3.Connection, name: str, now: float) -> None:
        live = [n for n, state in db.execute(f"SELECT t.name, {STATE} FROM {MADE_BY}", {"now": now})
                if state == "active"]
        if name in live:
            raise Refused("there is a token with this name already")
        if len(live) >= MAX_LIVE:
            raise Refused(f"there can be {MAX_LIVE} tokens; revoke one first")

    def room(self, name: str) -> None:
        """Raises Refused if there cannot be one more of this name now. Ask before a code is used up: `make` asks
        again."""
        with self._db() as db:
            self._room(db, name, time.time())

    def make(self, name: str, view: str, events: bool, days: int, maker: tuple[str, bytes] | None,
             record: Callable[[str], None], *, places: Iterable[tuple[str, str, str]] | None = None) -> dict:
        """The new token, whole, for the only time. `record` writes the audit record; if it fails there is no token.
        `places`: (node, sensor, zone or line) that it is limited to, None for a token that is not. Only a viewer's
        token can be, and to one place at least. Whether they are shown now is for who calls this to ask."""
        if places is not None:
            places = set(places)
            if view != "viewer" or not places:
                raise Refused("only a viewer's token can be limited to places, and to one at least")
        now, token_id, secret = time.time(), secrets.token_hex(4), secrets.token_urlsafe(32)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not maker or not db.execute("SELECT 1 FROM users WHERE name=? AND salt=? AND role='admin'",
                                           maker).fetchone():
                raise Refused("your account was changed meanwhile; sign in again")
            self._room(db, name, now)
            record(token_id)
            db.execute("DELETE FROM token_places WHERE id=?", (token_id,))  # left by one that an older version deleted
            db.executemany("INSERT INTO token_places VALUES (?,?,?,?)", [(token_id, *p) for p in places or ()])
            db.execute("INSERT INTO tokens (id, hash, name, view, events, maker, maker_salt, made, expires) "
                       "VALUES (?,?,?,?,?,?,?,?,?)",
                       (token_id, _hash(secret, places is not None), name, view, int(events), *maker, now,
                        now + days * 86400))
        return {"id": token_id, "token": f"{MARK}{token_id}_{secret}"}

    def check(self, header: str) -> tuple[dict | None, dict]:
        """(the token, {}) if it is good, else (None, what the audit log may be told of it). Its `places` are a set of
        (node, sensor, zone or line), or `EVERYWHERE`."""
        if m := FORM.fullmatch(header):
            with self._db() as db:
                row = db.execute(f"SELECT t.hash, t.name, t.view, t.events, {STATE}, {GIVEN} FROM {MADE_BY} "
                                 "WHERE t.id=:id", {"now": time.time(), "id": m[1]}).fetchone()
            places = frozenset(map(tuple, json.loads(row[5]))) if row else frozenset()
            # revoking erased the hash. Places with another view than a viewer's are not from here: refused
            if row and (row[4] == "revoked" or (hmac.compare_digest(row[0], _hash(m[2], bool(places)))
                                                and (not places or row[2] == "viewer"))):
                if row[4] == "active":
                    return {"id": m[1], "name": row[1], "view": row[2], "events": bool(row[3]),
                            "places": places or EVERYWHERE}, {}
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

    def once_a_day(self, what: str, address: str, record: Callable[[], None]) -> bool:
        """Calls `record` for the first `what` of a day (UTC) from an address, and for few addresses, so that a tool
        that asks every second does not fill the audit log. If it fails, the next request tries again. False if
        another request has been at the same for a second: whoever waits for core holds up nobody for longer."""
        if not self._due(what, address):
            return True
        slot = self._slots.setdefault(what, threading.Lock())
        if not slot.acquire(timeout=1):
            return False
        try:
            self._once(what, address, record)
        finally:
            slot.release()
        return True

    def try_once_a_day(self, what: str, address: str, record: Callable[[], None]) -> None:
        """The same, for a request that is answered whether or not this works: beside it, and one at a time for each
        `what`. Anybody can send wrong tokens, and they must not all wait for a core that cannot be written."""
        if not self._due(what, address):
            return
        slot = self._slots.setdefault(what, threading.Lock())
        if not slot.acquire(blocking=False):
            return

        def run() -> None:
            try:
                self._once(what, address, record)
            except Exception as exc:  # noqa: BLE001 - nobody waits for it
                logging.getLogger("signalweave.api").warning("a record that is made once a day was not made (%s)",
                                                             type(exc).__name__)
            finally:
                slot.release()
        try:
            threading.Thread(target=run, name="token-record", daemon=True).start()
        except RuntimeError:  # too many threads
            slot.release()

    def _due(self, what: str, address: str) -> bool:
        today = _day(time.time())
        with self._db() as db:
            seen = {a for (a,) in db.execute("SELECT address FROM token_days WHERE what=? AND day=?", (what, today))}
        seen |= {a for w, day, a in self._unmarked if (w, day) == (what, today)}
        return address not in seen and len(seen) < ADDRESSES

    def _once(self, what: str, address: str, record: Callable[[], None]) -> None:
        """For who has the slot of `what`. The mark comes after the record, so that one always stands for a record: at
        worst there is a second. Nor are the accounts locked while `record` waits for core."""
        if not self._due(what, address):
            return
        mark = what, _day(time.time()), address
        record()
        try:
            with self._db() as db:
                db.execute("INSERT OR IGNORE INTO token_days VALUES (?,?,?)", mark)
        except sqlite3.Error:  # or each request would be recorded while the accounts cannot be written
            self._unmarked = {m for m in self._unmarked if m[1] == mark[1]} | {mark}

    def tidy(self) -> None:
        """Deletes the tokens that have been over for long enough, and the days with the addresses of tools. Only what
        was past at the last look too: a clock that is wrong for a moment must not delete anything."""
        now = time.time()
        before, self._looked = self._looked, now
        if before is None:
            return
        first, last = min(before, now), max(before, now)
        with self._db() as db:
            db.execute("DELETE FROM tokens WHERE COALESCE(revoked, expires)<? "
                       "AND ?||id NOT IN (SELECT what FROM token_days)", (first - KEPT_S, UNTOLD))
            db.execute("DELETE FROM token_places WHERE id NOT IN (SELECT id FROM tokens)")
            db.execute("DELETE FROM token_days WHERE (day<? OR day>?) AND substr(what, 1, ?)<>?",
                       (_day(first - DAYS_KEPT * 86400), _day(last + DAYS_KEPT * 86400), len(UNTOLD), UNTOLD))

    def listed(self) -> list[Mapping]:
        """Every token but its secret, the newest first. `places`, sorted: none for a token that is not limited."""
        now = time.time()
        with self._db() as db:
            db.row_factory = sqlite3.Row
            return [{**dict(row), "places": sorted(map(tuple, json.loads(row["places"])))} for row in db.execute(
                "SELECT t.id, t.name, t.view, t.events, t.maker, t.made, t.expires, t.revoked, t.used_at, t.used_from,"
                f" {STATE} AS state, {GIVEN} AS places FROM {MADE_BY} WHERE COALESCE(t.revoked, t.expires)>=:kept "
                "ORDER BY t.made DESC, t.id", {"now": now, "kept": now - KEPT_S})]

    def revoke(self, token_id: str, by: str | None = None) -> str | None:
        """Its name if this ended it, "" if it was revoked before, None if there is none. `by`: who did it, for the
        audit log; `tell` makes that record."""
        with self._db() as db:
            row = db.execute("SELECT name FROM tokens WHERE id=?", (token_id,)).fetchone()
            done = db.execute("UPDATE tokens SET revoked=?, hash='' WHERE id=? AND revoked IS NULL",
                              (time.time(), token_id)).rowcount
            if done and by:
                db.execute("INSERT INTO token_days VALUES (?,?,?)", (UNTOLD + token_id, _day(time.time()), by))
        return row and (row[0] if done else "")

    def untold(self, token_id: str) -> bool:
        """Whether the audit log does not have the revocation of this token yet."""
        with self._db() as db:
            return db.execute("SELECT 1 FROM token_days WHERE what=?", (UNTOLD + token_id,)).fetchone() is not None

    def tell(self, record: Callable[[dict], None]) -> None:
        """Calls `record` for each revocation that the audit log does not have yet. What fails is still there the next
        time; a crash in between gives a second record, never none. The token itself may be gone with its maker."""
        with self._telling:
            with self._db() as db:
                rows = db.execute("SELECT d.what, d.address, t.name FROM token_days d LEFT JOIN tokens t "
                                  "ON d.what=?||t.id WHERE substr(d.what, 1, ?)=? ORDER BY t.revoked, d.what",
                                  (UNTOLD, len(UNTOLD), UNTOLD)).fetchall()
            for what, by, name in rows:
                if what not in self._told:
                    record({"by": by, "id": what.removeprefix(UNTOLD), **({"name": name} if name else {})})
                    self._told.add(what)
                with self._db() as db:
                    db.execute("DELETE FROM token_days WHERE what=?", (what,))
                self._told.discard(what)
