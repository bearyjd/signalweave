"""The second step at sign-in (ADR-0034, experimental): a code from an authenticator app (TOTP, RFC 6238), or one of
eight recovery codes. Which sessions count is decided in `AuthStore.who` alone. Nothing here puts a key or a code in
a message, and only the answer to a set-up has them."""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import struct
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from urllib.parse import quote

from .auth import GIVEN_PASSWORD, HAS_STEP, LIMITED, MUST_STEP, RULE, SHUT, AuthStore, forget_step, session_key

STEP_S = 30
KEY_BYTES = 20  # what every app takes: SHA-1, 6 digits, 30 seconds
CODES = 8
RULES = ("nobody", "admins", "everyone")  # the later ones ask for more
TRIES = ((5, 300), (20, 86400))  # wrong codes of an account: at most so many in so many seconds
AHEAD_S = 300  # a try that seems to come later than this from now was made with a clock that was ahead
SETUP_S = 600  # to finish a set-up
SETUP_TRIES = 10
USED_KEPT = 20  # used codes of an account; three fit at any time
TELL_FROM = 4  # so many wrong codes in a day are told at the next sign-in
APP_CODE = re.compile(r"[0-9]{6}")
RECOVERY_CODE = re.compile(r"[A-Z2-7]{16}")
SECRETS = ("second_step", "recovery_codes", "used_codes")


class Wrong(Exception):
    """The code does not count. The message is a fixed text, fit to show. `counted`: it used up a try."""

    def __init__(self, text: str, counted: bool = False, wait: bool = False):
        super().__init__(text)
        self.counted, self.wait = counted, wait


class Refused(ValueError):
    """The message is a fixed text, fit to show."""


def code_at(key: bytes, step: int) -> str:
    digest = hmac.digest(key, struct.pack(">Q", step), "sha1")
    at = digest[-1] & 15
    return f"{(int.from_bytes(digest[at:at + 4], 'big') & 0x7FFFFFFF) % 1_000_000:06d}"


def step_of(key: bytes, code: str, now: float) -> int | None:
    """The step of the code, if it is one of now, of the one before or of the one after: clocks differ a little."""
    if not APP_CODE.fullmatch(code):
        return None
    at = int(now // STEP_S)
    fits = [step for step in (at, at - 1, at + 1) if hmac.compare_digest(code_at(key, step), code)]
    return fits[0] if fits else None


def plain(given: str) -> str:
    """As it was meant: without the gaps, and without what a recovery code never has but looks like it on paper."""
    code = re.sub(r"[\s-]", "", given).upper()
    return code if APP_CODE.fullmatch(code) else code.translate(str.maketrans("018", "OIB"))


def is_app_code(given: str) -> bool:
    return bool(APP_CODE.fullmatch(plain(given)))


def shown(text: str) -> str:
    """In groups of four, to type or to write down."""
    return " ".join(text[i:i + 4] for i in range(0, len(text), 4))


def link(name: str, key: bytes) -> str:
    """What an authenticator app on the same device opens."""
    return (f"otpauth://totp/SignalWeave:{quote(name, safe='', errors='replace')}"
            f"?secret={base64.b32encode(key).decode()}&issuer=SignalWeave&algorithm=SHA1&digits=6&period=30")


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


class SecondStep:
    def __init__(self, auth: AuthStore):
        self.auth = auth

    @contextmanager
    def _writing(self) -> Iterator[sqlite3.Connection]:
        """One transaction that nothing else writes beside. All of it or, after any error, nothing."""
        db = self.auth._db()
        db.isolation_level = None
        try:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        finally:
            db.close()  # which takes back what was not committed

    # -- what is asked of an account ----------------------------------------------------------------------
    def state(self, name: str) -> str:
        """"on": it has a second step. "due": it has none, and the rule asks for one. "off": neither."""
        with self.auth._db() as db:
            has, must = db.execute(f"SELECT {HAS_STEP}, {MUST_STEP} FROM users u WHERE name=?", (name,)
                                   ).fetchone() or (0, 0)
        return "on" if has else "due" if must else "off"

    def about(self, name: str) -> dict:
        """For the account's own page. Nothing secret."""
        now = time.time()
        with self.auth._db() as db:
            since, must = db.execute(f"SELECT (SELECT since FROM second_step x WHERE x.name=u.name), {MUST_STEP} "
                                     "FROM users u WHERE name=?", (name,)).fetchone() or (None, 0)
            left = db.execute("SELECT count(*) FROM recovery_codes WHERE name=?", (name,)).fetchone()[0]
            wrong = self._tries(db, name, now)
        return {"on": since is not None, "since": since, "required": bool(must), "codes_left": left,
                "wrong_codes": len(wrong) if len(wrong) >= TELL_FROM else 0}

    def accounts(self, db: sqlite3.Connection | None = None) -> tuple[str, list[dict]]:
        """(the rule, every account with its role and whether it has a second step). `places`: how many a limited
        account was given; the others do not have it. `shut`, only if it is: see `auth.SHUT`. `given`, only if so: the
        person has not chosen a password yet. `db`: to ask inside a transaction."""
        with nullcontext(db) if db else self.auth._db() as db:
            rule = db.execute(f"SELECT {RULE}").fetchone()[0]
            return rule, [{"name": name, "role": role, "on": bool(on), **({"places": places} if limited else {}),
                           **({"shut": True} if shut else {}), **({"given": True} if given else {})}
                          for name, role, on, limited, places, shut, given in db.execute(
                f"SELECT u.name, u.role, {HAS_STEP}, {LIMITED}, (SELECT count(*) FROM places p WHERE p.name=u.name), "
                f"{SHUT}, {GIVEN_PASSWORD} FROM users u ORDER BY u.name")]

    # -- a code -------------------------------------------------------------------------------------------
    @staticmethod
    def _tries(db: sqlite3.Connection, name: str, now: float) -> list[float]:
        longest = max(seconds for _, seconds in TRIES)
        return [at for (at,) in db.execute("SELECT at FROM code_tries WHERE name=? AND at>? AND at<=?",
                                           (name, now - longest, now + AHEAD_S))]

    def _count(self, name: str) -> int | None:
        """Counts a try, which is stored before anything is compared: neither guesses at the same time nor a disk that
        is full get one for nothing. Its row, or None if there were too many."""
        now = time.time()
        with self._writing() as db:
            tries = self._tries(db, name, now)
            if any(sum(at > now - seconds for at in tries) >= most for most, seconds in TRIES):
                return None
            return db.execute("INSERT INTO code_tries VALUES (?,?)", (name, now)).lastrowid

    @contextmanager
    def proved(self, name: str, given: str) -> Iterator[tuple[sqlite3.Connection, str]]:
        """(the transaction, "app" or "recovery") if the code is good now, else Wrong. The code is used up together with
        what is done inside: if that fails, it is still good, and no recovery code is lost to a full disk. Nothing in
        here knows the password, so it cannot reset the count; and a recovery code is not held up by it."""
        code = plain(given)
        app, mine = bool(APP_CODE.fullmatch(code)), self._count(name)
        if app and mine is None:
            raise Wrong("Too many wrong codes for this account. Use a recovery code, or wait: 5 minutes, or up to a "
                        "day if it happened often.", wait=True)
        try:
            with self._writing() as db:
                if app:
                    self._use_app(db, name, code)
                elif not (RECOVERY_CODE.fullmatch(code) and db.execute(
                        "DELETE FROM recovery_codes WHERE name=? AND hash=?", (name, _hash(code))).rowcount):
                    raise Wrong("This code is not right.", counted=mine is not None)
                db.execute("DELETE FROM code_tries WHERE rowid=?", (mine,))
                yield db, "app" if app else "recovery"
        except Wrong:
            raise
        except BaseException:  # the code was good, and the server at fault: that is no wrong try
            with suppress(sqlite3.Error), self._writing() as db:
                db.execute("DELETE FROM code_tries WHERE rowid=?", (mine,))
            raise

    @staticmethod
    def _use_app(db: sqlite3.Connection, name: str, code: str) -> None:
        row = db.execute("SELECT secret FROM second_step WHERE name=?", (name,)).fetchone()
        step = step_of(row[0], code, time.time()) if row else None
        if step is None:
            raise Wrong("This code is not right. Use the one that the app shows now. If none fits, the clock of the "
                        "server or of the phone is wrong: use a recovery code.", counted=True)
        # each step by itself, not "later than the last one": after a clock that was far ahead no code would be
        if not db.execute("INSERT OR IGNORE INTO used_codes VALUES (?,?)", (name, step)).rowcount:
            raise Wrong("This code was used already. Wait for the next one, up to 30 seconds.", counted=True)
        db.execute("DELETE FROM used_codes WHERE name=:n AND rowid NOT IN "
                   "(SELECT rowid FROM used_codes WHERE name=:n ORDER BY rowid DESC LIMIT :kept)",
                   {"n": name, "kept": USED_KEPT})

    # -- setting it up ------------------------------------------------------------------------------------
    def begin(self, name: str, session: str = "") -> dict:
        """A new key, which voids one that was begun before. What the account has now stays until `turning_on`, which
        takes the same `session` (a token): another one, stolen perhaps, cannot use up its tries. None at sign-in."""
        key = secrets.token_bytes(KEY_BYTES)
        with self._writing() as db:
            db.execute("INSERT OR REPLACE INTO second_step_started VALUES (?,?,?,0,?)",
                       (name, key, time.time(), session_key(session)))
        return {"key": shown(base64.b32encode(key).decode()), "link": link(name, key)}

    @contextmanager
    def turning_on(self, name: str, given: str, session: str = "", *, first: bool
                   ) -> Iterator[tuple[sqlite3.Connection, list[str]]]:
        """(the transaction, the new recovery codes) if the code is one of the key that was begun, else Wrong. A begun
        key has few tries of its own, so nobody can use up those of the account here. `first`: only for an account that
        has none yet; to put another in its place takes a code of the one it has."""
        now = time.time()
        with self._writing() as db:
            if not db.execute("UPDATE second_step_started SET tries=tries+1 WHERE name=? AND session=? AND tries<? "
                              "AND abs(at-?)<?", (name, session_key(session), SETUP_TRIES, now, SETUP_S)).rowcount:
                raise Wrong("This set-up is over. Start again, and use the new key.", wait=True)
        with self._writing() as db:
            if first and db.execute("SELECT 1 FROM second_step WHERE name=?", (name,)).fetchone():
                raise Wrong("This account has a second step now. Sign in again.", wait=True)
            row = db.execute("SELECT secret FROM second_step_started WHERE name=? AND session=?",
                             (name, session_key(session))).fetchone()
            step = step_of(row[0], plain(given), time.time()) if row else None
            if step is None:
                raise Wrong("This code does not fit the key. Use the one that the app shows now, for the key you "
                            "entered last. If none fits, compare the clocks of the server and of the phone.")
            forget_step(db, name)
            db.execute("INSERT INTO second_step VALUES (?,?,?)", (name, row[0], now))
            db.execute("INSERT INTO used_codes VALUES (?,?)", (name, step))
            yield db, self._new_codes(db, name)

    @staticmethod
    def _new_codes(db: sqlite3.Connection, name: str) -> list[str]:
        codes = [base64.b32encode(secrets.token_bytes(10)).decode() for _ in range(CODES)]
        db.execute("DELETE FROM recovery_codes WHERE name=?", (name,))
        db.executemany("INSERT INTO recovery_codes VALUES (?,?)", [(name, _hash(code)) for code in codes])
        return [shown(code) for code in codes]

    @staticmethod
    def only_session(db: sqlite3.Connection, name: str, token: str) -> None:
        """Ends the other sessions of the account, and this one counts as made with the second step just shown."""
        db.execute("DELETE FROM sessions WHERE name=? AND token_hash<>?", (name, session_key(token)))
        db.execute("INSERT OR IGNORE INTO stepped SELECT token_hash FROM sessions WHERE token_hash=?",
                   (session_key(token),))

    def new_codes(self, name: str, record: Callable[[], None],
                  guard: Callable[[sqlite3.Connection], None] = lambda db: None) -> list[str]:
        """Eight new recovery codes; the ones before are void. `guard`: see `reset`."""
        with self._writing() as db:
            guard(db)
            if not db.execute("SELECT 1 FROM second_step WHERE name=?", (name,)).fetchone():
                raise Refused("this account has no second step")
            codes = self._new_codes(db, name)
            record()
        return codes

    # -- without it again ---------------------------------------------------------------------------------
    def turn_off(self, name: str, record: Callable[[], None],
                 guard: Callable[[sqlite3.Connection], None] = lambda db: None) -> None:
        """By the person. Not while the rule asks for it. `guard`: see `reset`."""
        with self._writing() as db:
            guard(db)
            must = db.execute(f"SELECT {MUST_STEP} FROM users u WHERE name=? AND {HAS_STEP}", (name,)).fetchone()
            if not must:
                raise Refused("this account has no second step")
            if must[0]:
                raise Refused("this server asks for a second step, so it cannot be turned off")
            forget_step(db, name)
            # one that did not count, such as an older version's, must not begin to
            db.execute("DELETE FROM sessions WHERE name=? AND token_hash NOT IN (SELECT token_hash FROM stepped)",
                       (name,))
            record()

    def reset(self, name: str, record: Callable[[], None] = lambda: None,
              guard: Callable[[sqlite3.Connection], None] = lambda db: None) -> bool:
        """For somebody who lost the phone: another admin, or the command on the server. It ends all sessions, because
        the phone may be signed in. False if there is none to take away. `guard`: raises if whoever asks may not any
        more."""
        with self._writing() as db:
            guard(db)
            had = db.execute("SELECT 1 FROM second_step WHERE name=?", (name,)).fetchone()
            forget_step(db, name)
            if had:
                db.execute("DELETE FROM sessions WHERE name=?", (name,))
                record()
        return bool(had)

    # -- the rule -----------------------------------------------------------------------------------------
    def set_rule(self, rule: str, by: str | None = None, record: Callable[[], None] = lambda: None,
                 guard: Callable[[sqlite3.Connection], None] = lambda db: None) -> None:
        """Who must have a second step. `by`: the admin who asks, who must have one to ask it of more people. That shows
        that codes fit the server's clock, and that one admin gets in. It ends the sessions made without one.
        `guard`: see `reset`."""
        if rule not in RULES:
            raise Refused(f"the rule is one of {', '.join(RULES)}")
        with self._writing() as db:
            guard(db)
            if by is not None and self.asks_more(rule, db) and not db.execute(
                    f"SELECT 1 FROM users u WHERE name=? AND role='admin' AND {HAS_STEP}", (by,)).fetchone():
                raise Refused("turn on your own second step first")
            db.execute("INSERT OR REPLACE INTO sign_in_rules VALUES ('second_step', ?)", (rule,))
            db.execute("DELETE FROM sessions WHERE token_hash NOT IN (SELECT token_hash FROM stepped) AND name IN "
                       f"(SELECT u.name FROM users u WHERE {HAS_STEP} OR {MUST_STEP})")
            record()

    def asks_more(self, rule: str, db: sqlite3.Connection | None = None) -> bool:
        now = (db or self.auth._db()).execute(f"SELECT {RULE}").fetchone()[0]
        return now in RULES and RULES.index(rule) > RULES.index(now)

    def tidy(self) -> None:
        """Deletes what is over: tries, set-ups that were not finished, and marks of sessions that are gone."""
        now = time.time()
        with self._writing() as db:
            db.execute("DELETE FROM code_tries WHERE at<? OR at>?", (now - max(s for _, s in TRIES), now + AHEAD_S))
            db.execute("DELETE FROM second_step_started WHERE abs(at-?)>=?", (now, SETUP_S))
            db.execute("DELETE FROM stepped WHERE token_hash NOT IN (SELECT token_hash FROM sessions)")
