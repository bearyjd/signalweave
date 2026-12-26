"""Which accounts see only the places they were given (ADR-0041, experimental). A place is a zone or a line, by its
name and those of its node and sensor. Whether a sign-in counts is decided in auth.py, what is shown in app.py. The
command (users.py) and the dialog of an admin (app.py) both change it only with what is here."""
from __future__ import annotations

import hashlib
import json
import shlex
import sqlite3
from collections.abc import Callable, Container, Iterable

from signalweave_events.privacy import redact

from . import names
from .auth import EVERYWHERE, GIVEN, LIMITED, LOST, SHUT, AuthStore, forget_limit, seal

Place = tuple[str, str, str]  # (node, sensor, zone or line), as `AlertRules.zones_shown` has them
Records = list[tuple[str, dict]]
Guard = Callable[[sqlite3.Connection], None]


class NotShown(ValueError):
    """These places are shown to no viewer now, so they cannot be given."""
    def __init__(self, places: set[Place]):
        super().__init__("No viewer is shown now: " + ", ".join("  ".join(p) for p in sorted(places)))
        self.places = places


class Changed(ValueError):
    """Somebody else changed the account since it was looked at."""
    def __init__(self) -> None:
        super().__init__("This account was changed since you opened this. Close it, open it again and look at what "
                         "is there now")


def a_role(role: str) -> str:
    return f"{'a' if role == 'viewer' else 'an'} {role}"


def _damage(name: str) -> str:
    return (f"The accounts file is damaged: {name} has places, but the row which says that it is limited is lost. Set "
            f"a new password first, with `add {shlex.quote(name)} --role viewer`: that repairs it, and the account "
            "stays limited")


def _whole(db: sqlite3.Connection, name: str) -> None:
    if db.execute(f"SELECT 1 FROM users u WHERE name=? AND {LOST}", (name,)).fetchone():
        raise ValueError(_damage(name))


ACCOUNT = f"SELECT name, role, {LIMITED}, {GIVEN}, {SHUT}, {LOST}, hex(salt) FROM users u"


def _account(row: tuple) -> dict:
    """Of a row of `ACCOUNT`: one statement, so all of it is of one moment. `seen` stands for the account as it is: its
    role, its password, and what it was given."""
    name, role, limited, given, shut, lost, salt = row
    places = sorted(map(tuple, json.loads(given)))
    return {"name": name, "role": role,
            "seen": hashlib.sha256(json.dumps([salt, role, limited, shut, places]).encode()).hexdigest(),
            **({"places": places} if limited else {}),
            **({"trouble": _trouble(name, role, lost), "damaged": bool(lost)} if shut else {})}


def _trouble(name: str, role: str, lost: int) -> str:
    """Why nobody can sign in to an account that is shut, and what to do, with the command on the server."""
    if lost:
        return f"Nobody can sign in as {name}. {_damage(name)}."
    typed = shlex.quote(name)
    again = f"add {typed}{'' if role == 'viewer' else ' --role viewer'}"
    return (f"Nobody can sign in as {name}: an older version, which knows no limits, set its password, or deleted the "
            "account and made it anew. If this is still the person that the places were given to, set a new password "
            f"with `{again}`. If the account may see all that {a_role(role)} sees, "
            f"`places {typed} --unlimited` lets it in with the password it has now.")


def same(db: sqlite3.Connection, name: str, seen: str | None) -> None:
    row = db.execute(f"{ACCOUNT} WHERE name=?", (name,)).fetchone()
    if seen is not None and not (row and _account(row)["seen"] == seen):
        raise Changed


def new_name(db: sqlite3.Connection, name: str, *, alike: bool = False) -> None:
    """ValueError if no account can be made under this name. `alike`: one may be there that looks the same."""
    if not names.allowed(name):
        raise ValueError(names.RULE)
    if names.look(name) == names.look(names.THE_COMMAND):
        raise ValueError("this name stands for the command in the audit log. Choose another name")
    if db.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
        raise ValueError("there is an account of this name")
    if not alike and (other := names.like(db, name)):
        raise ValueError(f"there is an account {other}, and one could be taken for the other. Choose another name")


def records(name: str, first: bool, new: Iterable[Place], gone: Iterable[Place]) -> Records:
    """What the audit log is to have of a change: (kind, detail)."""
    moved = {key: ["/".join(map(redact, place)) for place in sorted(places)]
             for key, places in (("added", new), ("taken", gone)) if places}
    return [*([("account.limited", {"user": name})] if first else []),
            *([("account.places", {"user": name, **moved})] if moved else [])]


class Limits:
    def __init__(self, auth: AuthStore):
        self.auth = auth

    def change(self, name: str, add: Iterable[Place] = (), remove: Iterable[Place] = (), *,
               shown: Container[Place] | None, seen: str | None = None, rehearse: bool = False,
               guard: Guard = lambda db: None, record: Callable[[Records], None] = lambda records: None
               ) -> tuple[bool, set[Place], set[Place]]:
        """Limits a viewer to places, or changes which. Every session of the account ends if anything changed, so that
        nothing stays on a screen. (whether it is limited only now, the places it did not have, those that were taken
        away). ValueError, and nothing is changed: `remove` has one that it was not given.
        `shown`: what viewers are shown now. Only that can be given, so that nothing mistyped waits to come true; None
        if it is not known, and then only `remove` can be. `seen`: what `overview` had with the account; if it is not
        that any more, `Changed`. `rehearse`: only says what would be done, or why not. `guard`:
        raises if whoever asks may not any more; asked in the transaction, so it still holds when that is written.
        `record` is called inside the change: if it fails, nothing is changed."""
        add, remove = set(add), set(remove)
        if unknown := {p for p in add if shown is None or p not in shown}:
            raise NotShown(unknown)
        with self.auth._db() as db:
            db.execute("BEGIN IMMEDIATE")
            guard(db)
            user = db.execute("SELECT role, salt, hash FROM users WHERE name=?", (name,)).fetchone()
            if not user:
                raise ValueError("there is no account of this name")
            same(db, name, seen)
            role, salt, stored = user
            if role != "viewer":
                raise ValueError(f"only a viewer can be limited to places, and {name} is {role}")
            _whole(db, name)
            had = self.auth.places_of(name, db)
            first, had = had == EVERYWHERE, set() if had == EVERYWHERE else had
            if first and remove:
                raise ValueError(f"{name} is not limited, so no place can be taken away")
            if add & remove or remove - had:
                raise ValueError("a place cannot be given and taken away at once" if add & remove else
                                 f"{name} was not given " + ", ".join("  ".join(p) for p in sorted(remove - had)))
            new = add - had
            if not (first or new or remove):
                return False, set(), set()
            if rehearse:
                return first, new, remove
            if first:
                db.execute("INSERT INTO limited VALUES (?,?)", (name, salt))
                db.execute("UPDATE users SET hash=? WHERE name=?", (seal(stored), name))
            db.executemany("DELETE FROM places WHERE name=? AND node=? AND sensor=? AND place=?",
                           [(name, *place) for place in remove])
            db.executemany("INSERT INTO places VALUES (?,?,?,?)", [(name, *place) for place in new])
            db.execute("DELETE FROM sessions WHERE name=?", (name,))
            record(records(name, first, new, remove))
        return first, new, remove

    def make(self, name: str, password: str, add: Iterable[Place], *, shown: Container[Place], rehearse: bool = False,
             guard: Guard = lambda db: None, record: Callable[[Records], None] = lambda records: None) -> None:
        """A new viewer that is limited to these places from its first moment. The password is one that was given: see
        `AuthStore.set_user`. ValueError: `new_name` or the password is refused."""
        with self.auth._db() as db:
            db.execute("BEGIN IMMEDIATE")
            guard(db)
            new_name(db, name)
            add = set(add)
            if unknown := {p for p in add if p not in shown}:
                raise NotShown(unknown)
            self.auth.set_user(name, password, "viewer", limited=True, db=db, given=True)
            db.executemany("INSERT INTO places VALUES (?,?,?,?)", [(name, *place) for place in add])
            if rehearse:
                db.rollback()
                return
            record([("account.added", {"user": name, "role": "viewer", "limited": True, "given": True}),
                    *records(name, False, add, ())])

    def seen(self, db: sqlite3.Connection) -> dict[str, str]:
        """For every account what stands for it as it is: see `_account`."""
        return {a["name"]: a["seen"] for a in map(_account, db.execute(ACCOUNT).fetchall())}

    def overview(self) -> list[dict]:
        """Every account that is limited or can be: `places`, only if it is; `seen` for `change` and `lift`; and
        `trouble`, only if nobody can sign in to it: why, and what to do."""
        with self.auth._db() as db:
            return [_account(row) for row in db.execute(
                f"{ACCOUNT} WHERE role='viewer' OR {LIMITED} ORDER BY name").fetchall()]

    def trouble(self, name: str) -> str | None:
        """Of one account, as in `overview`."""
        return next((a.get("trouble") for a in self.overview() if a["name"] == name), None)

    def lift(self, name: str, *, seen: str | None = None, rehearse: bool = False,
             only_viewer: bool = False, guard: Guard = lambda db: None,
             record: Callable[[Records], None] = lambda records: None) -> bool:
        """The account sees all that its role sees again, with the password it has. False if it was not limited.
        ValueError: the file is damaged. `only_viewer`: ValueError too if an older version gave it another role, which
        this would let in. The rest as in `change`."""
        with self.auth._db() as db:
            db.execute("BEGIN IMMEDIATE")
            guard(db)
            same(db, name, seen)
            _whole(db, name)
            row = db.execute("SELECT u.hash, u.salt=l.salt, u.role FROM limited l JOIN users u ON u.name=l.name "
                             "WHERE l.name=?", (name,)).fetchone()
            if not row:
                return False
            stored, sealed, role = row
            if only_viewer and role != "viewer":
                raise ValueError(f"{name} is {role}, and would be let in as that. On the server, `add "
                                 f"{shlex.quote(name)} --role viewer` makes it a viewer that keeps its places, and "
                                 f"`places {shlex.quote(name)} --unlimited` lets it in as {a_role(role)}")
            if rehearse:
                return True
            if sealed:  # else an older version has set another password meanwhile, as it stores them
                db.execute("UPDATE users SET hash=? WHERE name=?", (seal(stored), name))
            forget_limit(db, name)
            db.execute("DELETE FROM sessions WHERE name=?", (name,))
            record([("account.unlimited", {"user": name})])
        return True
