"""Local accounts, sessions and login throttling. No external identity provider."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import nullcontext

ROLES = ("viewer", "operator", "admin")  # each includes the ones before it
SESSION_S = 12 * 3600
MAX_FAILURES, LOCKOUT_S = 5, 300
MAX_FAILURES_PER_IP = 20  # bounds guessing across names, and the audit rows it can create
MIN_PASSWORD, MAX_PASSWORD = 12, 256  # the sign-in cuts off what is longer, so that would never fit

# secondstep.py. Whether the account `u` has a second step, and whether the rule of this server asks for one. A rule
# that this version does not know counts as the strictest: who is concerned sets one up at the next sign-in.
HAS_STEP = "EXISTS(SELECT 1 FROM second_step x WHERE x.name=u.name)"
RULE = "COALESCE((SELECT value FROM sign_in_rules WHERE key='second_step'), 'nobody')"
MUST_STEP = f"(CASE {RULE} WHEN 'nobody' THEN 0 WHEN 'admins' THEN u.role='admin' ELSE 1 END)"
# places.py: whether the account sees only the places it was given (ADR-0041). An older version knows nothing of that,
# so it must not let such an account in: its password hash is stored inverted, and its sessions under another key.
HAS_PLACES = "EXISTS(SELECT 1 FROM places p WHERE p.name=u.name)"
LIMITED = f"(EXISTS(SELECT 1 FROM limited l WHERE l.name=u.name) OR {HAS_PLACES})"
# only in a damaged file. It is limited, but whether its hash is inverted is not known, so nobody can sign in
LOST = f"({HAS_PLACES} AND NOT EXISTS(SELECT 1 FROM limited l WHERE l.name=u.name))"
LIMITED_TOKEN = "lim."
CODE_ASKED, NEW_PASSWORD_ASKED = "code asked:", "new password asked:"  # with a name, in token_days
EVERYWHERE = "everywhere"  # the places of an account that is not limited. Never None: so nothing missing means this
# an older version has set its password, or made it anew, or the row is lost: nobody can sign in until an admin decides
SHUT = f"(EXISTS(SELECT 1 FROM limited l WHERE l.name=u.name AND l.salt<>u.salt) OR {LOST})"
GIVEN = "(SELECT json_group_array(json_array(p.node, p.sensor, p.place)) FROM places p WHERE p.name=u.name)"
# accounts.py (ADR-0042): the password is one that an admin gave, so somebody else knows it. It holds for that password
# only: whoever sets another one, an older version too, leaves a row that says nothing
GIVEN_PASSWORD = "EXISTS(SELECT 1 FROM given_passwords g WHERE g.name=u.name AND g.salt=u.salt)"
STARTED = ("CREATE TABLE IF NOT EXISTS second_step_started (name TEXT PRIMARY KEY, secret BLOB NOT NULL,"
           " at REAL NOT NULL, tries INTEGER NOT NULL, session TEXT NOT NULL)")


def _name_key(ip: str, name: str) -> str:
    """The throttle's key for one name from one address. The name is hashed: people type passwords into that box,
    and the table must not keep what was typed (the audit log leaves a failed name out for the same reason)."""
    return f"{ip}\0{hashlib.sha256(name.encode(errors='replace')).hexdigest()}"


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)


def password_trouble(password: object) -> str | None:
    """Why this cannot be a password, if it cannot."""
    if isinstance(password, str) and MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        return None
    return f"a password must have {MIN_PASSWORD} to {MAX_PASSWORD} characters"


def session_key(token: str) -> str:
    sealed = "limited:" if token.startswith(LIMITED_TOKEN) else ""
    return hashlib.sha256((sealed + token).encode()).hexdigest()


def seal(stored: bytes) -> bytes:
    """The password hash of a limited account as it is stored, and back again. It stops an older program, which compares
    the bytes as they are, and nobody who has the file."""
    return bytes(b ^ 255 for b in stored)


def forget_asked(db: sqlite3.Connection, name: str) -> None:
    """That it was recorded today that somebody used the password and stopped there (`Tokens.once_a_day`): of another
    password, or another account of this name, it is to be recorded again."""
    db.execute("DELETE FROM token_days WHERE what IN (?,?)", (CODE_ASKED + name, NEW_PASSWORD_ASKED + name))


def forget_limit(db: sqlite3.Connection, name: str) -> None:
    db.execute("DELETE FROM limited WHERE name=?", (name,))
    db.execute("DELETE FROM places WHERE name=?", (name,))


def forget_step(db: sqlite3.Connection, name: str) -> None:
    """All that belongs to the second step of an account, with nothing left of the key in the file's free space."""
    db.execute("PRAGMA secure_delete=ON")
    for table in ("second_step", "second_step_started", "used_codes", "recovery_codes", "code_tries"):
        db.execute(f"DELETE FROM {table} WHERE name=?", (name,))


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
                "CREATE TABLE IF NOT EXISTS token_places (id TEXT NOT NULL, node TEXT NOT NULL, sensor TEXT NOT NULL,"
                " place TEXT NOT NULL, PRIMARY KEY (id, node, sensor, place));"
                "CREATE TABLE IF NOT EXISTS token_days (what TEXT NOT NULL, day TEXT NOT NULL, address TEXT NOT NULL,"
                " PRIMARY KEY (what, day, address));"
                # secondstep.py (ADR-0034), for the same reason in tables of its own
                "CREATE TABLE IF NOT EXISTS second_step (name TEXT PRIMARY KEY, secret BLOB NOT NULL,"
                " since REAL NOT NULL);"
                f"{STARTED};"
                "CREATE TABLE IF NOT EXISTS used_codes (name TEXT NOT NULL, step INTEGER NOT NULL,"
                " PRIMARY KEY (name, step));"
                "CREATE TABLE IF NOT EXISTS recovery_codes (name TEXT NOT NULL, hash TEXT NOT NULL,"
                " PRIMARY KEY (name, hash));"
                "CREATE TABLE IF NOT EXISTS code_tries (name TEXT NOT NULL, at REAL NOT NULL);"
                "CREATE TABLE IF NOT EXISTS stepped (token_hash TEXT PRIMARY KEY);"  # sessions made with a second step
                "CREATE TABLE IF NOT EXISTS sign_in_rules (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                # places.py (ADR-0041). `salt`: that of the password that was sealed
                "CREATE TABLE IF NOT EXISTS limited (name TEXT PRIMARY KEY, salt BLOB NOT NULL);"
                "CREATE TABLE IF NOT EXISTS places (name TEXT NOT NULL, node TEXT NOT NULL, sensor TEXT NOT NULL,"
                " place TEXT NOT NULL, PRIMARY KEY (name, node, sensor, place));"
                # accounts.py (ADR-0042). `salt`: that of the password that was given
                "CREATE TABLE IF NOT EXISTS given_passwords (name TEXT PRIMARY KEY, salt BLOB NOT NULL);")
            if not self._has_session(db):  # of a build that was never released. It has only set-ups not finished
                db.execute("BEGIN IMMEDIATE")
                if not self._has_session(db):  # or another process was at it first, and somebody has begun one since
                    db.execute("DROP TABLE second_step_started")
                    db.execute(STARTED)

    @staticmethod
    def _has_session(db: sqlite3.Connection) -> bool:
        return any(column[1] == "session" for column in db.execute("PRAGMA table_info(second_step_started)"))

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def set_user(self, name: str, password: str, role: str, *, limited: bool = False,
                 db: sqlite3.Connection | None = None, given: bool = False) -> None:
        """A new account, or a new password. An account that is limited stays so; `limited`: it is from now on. `db`:
        to do it as a part of a transaction that writes. `given`: by somebody else, so the person has to choose another
        at the next sign-in."""
        if role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}")
        if trouble := password_trouble(password):
            raise ValueError(trouble)
        salt = os.urandom(16)
        with nullcontext(db) if db else self._db() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
                forget_step(db, name)  # of an account that an older version deleted: nobody could sign in to this one
                forget_limit(db, name)
            limited = limited or self._limited(db, name)
            if limited and role != "viewer":
                raise ValueError("only a viewer can be limited to places: take the limit away first")
            # the second step stays: a lost password must not remove it. But who tried codes with the old one is out
            db.execute("DELETE FROM code_tries WHERE name=?", (name,))
            db.execute("DELETE FROM second_step_started WHERE name=?", (name,))
            stored = _hash(password, salt)
            if limited:
                stored = seal(stored)
                db.execute("INSERT OR REPLACE INTO limited VALUES (?,?)", (name, salt))
            db.execute("INSERT OR REPLACE INTO users VALUES (?,?,?,?)", (name, role, salt, stored))
            db.execute("DELETE FROM given_passwords WHERE name=?", (name,))
            if given:
                db.execute("INSERT INTO given_passwords VALUES (?,?)", (name, salt))
            forget_asked(db, name)  # of any new password, not only a given one
            db.execute("DELETE FROM sessions WHERE name=?", (name,))  # credential change ends sessions

    def delete_user(self, name: str, db: sqlite3.Connection | None = None) -> None:
        with nullcontext(db) if db else self._db() as db:
            db.execute("DELETE FROM users WHERE name=?", (name,))
            db.execute("DELETE FROM sessions WHERE name=?", (name,))
            db.execute("DELETE FROM token_places WHERE id IN (SELECT id FROM tokens WHERE maker=?)", (name,))
            db.execute("DELETE FROM tokens WHERE maker=?", (name,))
            db.execute("DELETE FROM given_passwords WHERE name=?", (name,))
            forget_step(db, name)
            forget_limit(db, name)
            forget_asked(db, name)

    @staticmethod
    def _limited(db: sqlite3.Connection, name: str) -> bool:
        """Only within a transaction that writes: an account that is gone is not limited either."""
        return bool(db.execute(f"SELECT 1 FROM users u WHERE name=? AND {LIMITED}", (name,)).fetchone())

    def places_of(self, name: str, db: sqlite3.Connection | None = None) -> frozenset[tuple[str, str, str]] | str:
        """(node, sensor, place) that a limited account was given, none perhaps, or `EVERYWHERE`. LookupError: there is
        no such account."""
        with nullcontext(db) if db else self._db() as db:
            row = db.execute(f"SELECT {LIMITED}, {GIVEN} FROM users u WHERE name=?", (name,)).fetchone()
        if not row:
            raise LookupError(name)
        return frozenset(map(tuple, json.loads(row[1]))) if row[0] else EVERYWHERE

    def shut(self, name: str) -> bool:
        with self._db() as db:
            return bool(db.execute(f"SELECT 1 FROM users u WHERE name=? AND {SHUT}", (name,)).fetchone())

    def attempt(self, ip: str, name: str) -> bool:
        """Count a login attempt; False if this caller is over a limit. Recorded before the password is
        checked, in one transaction, so parallel guesses cannot all slip under the limit."""
        db = self._db()
        db.isolation_level = None
        try:
            db.execute("BEGIN IMMEDIATE")
            # those that seem to come later were made with a clock that was ahead: they would lock out until it is then
            db.execute("DELETE FROM failures WHERE at<? OR at>?", (time.time() - LOCKOUT_S, time.time() + LOCKOUT_S))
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
        """Whether this is the account's password. Call attempt() first: it has the limits."""
        with self._db() as db:
            row = db.execute(f"SELECT salt, CASE WHEN {LOST} THEN x'' ELSE hash END, {LIMITED} FROM users u "
                             "WHERE name=?", (name,)).fetchone()
        salt, expected, limited = row or (b"\0" * 16, b"", 0)  # same work for unknown users
        if limited:  # a password that an older version has set since is not sealed, so it does not fit
            expected = seal(expected)
        if not hmac.compare_digest(_hash(password, salt), expected):
            return False
        with self._db() as db:
            db.execute("DELETE FROM failures WHERE key=?", (_name_key(ip, name),))
            db.execute("DELETE FROM failures WHERE rowid=(SELECT rowid FROM failures WHERE key=? LIMIT 1)", (ip,))
        return True

    def password_of(self, name: str) -> bytes | None:
        """What stands for the password as it is now. Ask before `confirm`: `open_session` wants the same one."""
        with self._db() as db:
            row = db.execute("SELECT salt FROM users WHERE name=?", (name,)).fetchone()
        return row and row[0]

    def must_choose(self, name: str) -> bool:
        """Whether the password of this account is one that an admin gave it. Then no session counts: see `who`."""
        with self._db() as db:
            return bool(db.execute(f"SELECT 1 FROM users u WHERE name=? AND {GIVEN_PASSWORD}", (name,)).fetchone())

    def choose(self, db: sqlite3.Connection, name: str, given: bytes | None, password: str) -> bytes | None:
        """The person's own password in place of the one that was `given` (as `password_of` had it). What stands for the
        new one, or None if the given one does not hold any more. Within a transaction, or it begins one."""
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        row = db.execute(f"SELECT role FROM users u WHERE name=? AND salt=? AND {GIVEN_PASSWORD}", (name, given)
                         ).fetchone()
        if not row:
            return None
        self.set_user(name, password, row[0], db=db)
        return db.execute("SELECT salt FROM users WHERE name=?", (name,)).fetchone()[0]

    def open_session(self, db: sqlite3.Connection, name: str, password: bytes | None, *, stepped: bool) -> str | None:
        """A session token, or None if the password was changed meanwhile. `stepped`: a second step was shown."""
        db.execute("DELETE FROM sessions WHERE expires<?", (time.time(),))
        token = (LIMITED_TOKEN if self._limited(db, name) else "") + secrets.token_urlsafe(32)
        if not db.execute("INSERT INTO sessions SELECT ?, name, ? FROM users WHERE name=? AND salt=?",
                          (session_key(token), time.time() + SESSION_S, name, password)).rowcount:
            return None
        if stepped:
            db.execute("INSERT INTO stepped VALUES (?)", (session_key(token),))
        return token

    def login(self, name: str, password: str, ip: str) -> str | None:
        """Return a session token made with the password alone, or None. Call attempt() first. Where a second step is
        needed, `session` does not take it."""
        now = self.password_of(name)
        if not self.confirm(name, password, ip):
            return None
        with self._db() as db:
            return self.open_session(db, name, now, stepped=False)

    def session(self, token: str, db: sqlite3.Connection | None = None) -> tuple[str, str] | None:
        """(name, role) for a live session. What is answered to it may depend on more: see `who`."""
        found = self.who(token, db)
        return found and found[:2]

    def who(self, token: str, db: sqlite3.Connection | None = None
            ) -> tuple[str, str, frozenset[tuple[str, str, str]] | str] | None:
        """(name, role, places) for a live session, the places as `places_of` has them. All of it is one statement: with
        a second one the account may be gone or no longer limited in between. And the token says whether it is limited:
        no row that is missing can make a limited session one that sees everything. Role is read fresh so demotion
        applies at once. The one place that decides whether a session counts: with a second step, or a rule that asks
        for one, only one that was made with it. So it does not matter who made the others, and when: an older version,
        or this one before that. The same for one that was made before the account was limited, or while it was.
        Nor does one count while the password is one that an admin gave (ADR-0042). `db`: to ask in a transaction."""
        limited = token.startswith(LIMITED_TOKEN)
        with nullcontext(db) if db else self._db() as db:
            row = db.execute(
                f"SELECT u.name, u.role, {GIVEN} FROM sessions s JOIN users u ON u.name=s.name "
                f"WHERE s.token_hash=? AND s.expires>? AND {LIMITED}=? AND NOT {LOST} "
                f"AND NOT {GIVEN_PASSWORD} AND (EXISTS(SELECT 1 FROM stepped t WHERE t.token_hash=s.token_hash)"
                f" OR NOT ({HAS_STEP} OR {MUST_STEP}))",
                (session_key(token), time.time(), limited)).fetchone()
        return row and (*row[:2], frozenset(map(tuple, json.loads(row[2]))) if limited else EVERYWHERE)

    def logout(self, token: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (session_key(token),))

    def renew(self, db: sqlite3.Connection, name: str, password: str, session: str) -> str | None:
        """A new password by the person, and a new session (a token) in place of the one that asks. All others end, and
        whoever has a copy of this one is out too. None if that session does not count."""
        if not (who := self.who(session, db)):
            return None
        stepped = db.execute("SELECT 1 FROM stepped WHERE token_hash=?", (session_key(session),)).fetchone()
        self.set_user(name, password, who[1], db=db)
        salt = db.execute("SELECT salt FROM users WHERE name=?", (name,)).fetchone()[0]
        return self.open_session(db, name, salt, stepped=bool(stepped))

    def logout_everywhere(self, name: str, db: sqlite3.Connection | None = None) -> int:
        """End every session of this account, the one that asks included. Returns how many had not run out."""
        with nullcontext(db) if db else self._db() as db:
            live = db.execute("DELETE FROM sessions WHERE name=? AND expires>?", (name, time.time())).rowcount
            db.execute("DELETE FROM sessions WHERE name=?", (name,))
            return live
