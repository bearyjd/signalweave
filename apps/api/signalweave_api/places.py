"""Which accounts see only the places they were given (ADR-0041, experimental). A place is a zone or a line, by its
name and those of its node and sensor. Whether a sign-in counts is decided in auth.py, what is shown in app.py."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from .auth import EVERYWHERE, LOST, AuthStore, forget_limit, seal

Place = tuple[str, str, str]  # (node, sensor, zone or line), as `AlertRules.zones_shown` has them


def _whole(db: sqlite3.Connection, name: str) -> None:
    if db.execute(f"SELECT 1 FROM users u WHERE name=? AND {LOST}", (name,)).fetchone():
        raise ValueError(f"The accounts file is damaged: {name} has places, but the row which says that it is limited "
                         f"is lost. Set a new password first, with `add {name} --role viewer`: that repairs it, and "
                         "the account stays limited")


class Limits:
    def __init__(self, auth: AuthStore):
        self.auth = auth

    def change(self, name: str, add: Iterable[Place] = (), remove: Iterable[Place] = ()) -> tuple[bool, set[Place],
                                                                                                set[Place]]:
        """Limits a viewer to places, or changes which. Every session of the account ends if anything changed, so that
        nothing stays on a screen. (whether it is limited only now, the places it did not have, those that were taken
        away). ValueError, and nothing is changed: `remove` has one that it was not given."""
        add, remove = set(add), set(remove)
        with self.auth._db() as db:
            db.execute("BEGIN IMMEDIATE")
            user = db.execute("SELECT role, salt, hash FROM users WHERE name=?", (name,)).fetchone()
            if not user:
                raise ValueError("there is no account of this name")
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
            if first:
                db.execute("INSERT INTO limited VALUES (?,?)", (name, salt))
                db.execute("UPDATE users SET hash=? WHERE name=?", (seal(stored), name))
            db.executemany("DELETE FROM places WHERE name=? AND node=? AND sensor=? AND place=?",
                           [(name, *place) for place in remove])
            db.executemany("INSERT INTO places VALUES (?,?,?,?)", [(name, *place) for place in new])
            db.execute("DELETE FROM sessions WHERE name=?", (name,))
        return first, new, remove

    def check(self, name: str) -> None:
        """ValueError: the file is damaged."""
        with self.auth._db() as db:
            _whole(db, name)

    def lift(self, name: str) -> bool:
        """The account sees all that viewers see again, with the password it has. False if it was not limited.
        ValueError: the file is damaged."""
        with self.auth._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _whole(db, name)
            row = db.execute("SELECT u.hash, u.salt=l.salt FROM limited l JOIN users u ON u.name=l.name "
                             "WHERE l.name=?", (name,)).fetchone()
            if not row:
                return False
            stored, sealed = row
            if sealed:  # else an older version has set another password meanwhile, as it stores them
                db.execute("UPDATE users SET hash=? WHERE name=?", (seal(stored), name))
            forget_limit(db, name)
            db.execute("DELETE FROM sessions WHERE name=?", (name,))
        return True
