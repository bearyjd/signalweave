"""Which accounts see only the places they were given (ADR-0041, experimental). A place is a zone or a line, by its
name and those of its node and sensor. Whether a sign-in counts is decided in auth.py, what is shown in app.py."""
from __future__ import annotations

from collections.abc import Iterable

from .auth import AuthStore, forget_limit, seal

Place = tuple[str, str, str]  # (node, sensor, zone or line), as `AlertRules.zones_shown` has them


class Limits:
    def __init__(self, auth: AuthStore):
        self.auth = auth

    def change(self, name: str, add: Iterable[Place] = (), remove: Iterable[Place] = ()) -> tuple[bool, set[Place],
                                                                                                set[Place]]:
        """Limits a viewer to places, or changes which. Every session of the account ends, so that nothing stays on a
        screen. (whether it is limited only now, the places it did not have, those that were taken away)."""
        with self.auth._db() as db:
            db.execute("BEGIN IMMEDIATE")
            user = db.execute("SELECT role, salt, hash FROM users WHERE name=?", (name,)).fetchone()
            if not user:
                raise ValueError("there is no account of this name")
            role, salt, stored = user
            if role != "viewer":
                raise ValueError(f"only a viewer can be limited to places, and {name} is {role}")
            had = self.auth.places_of(name, db)
            if had is None:
                db.execute("INSERT INTO limited VALUES (?,?)", (name, salt))
                db.execute("UPDATE users SET hash=? WHERE name=?", (seal(stored), name))
            gone = set(remove) & (had or set())
            new = set(add) - (had or set())
            db.executemany("DELETE FROM places WHERE name=? AND node=? AND sensor=? AND place=?",
                           [(name, *place) for place in gone])
            db.executemany("INSERT INTO places VALUES (?,?,?,?)", [(name, *place) for place in new])
            db.execute("DELETE FROM sessions WHERE name=?", (name,))
        return had is None, new, gone

    def lift(self, name: str) -> bool:
        """The account sees all that viewers see again, with the password it has. False if it was not limited."""
        with self.auth._db() as db:
            db.execute("BEGIN IMMEDIATE")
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
