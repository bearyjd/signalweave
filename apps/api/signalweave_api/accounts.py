"""Making, changing and deleting accounts (ADR-0042, experimental). The dashboard (app.py) and the command (users.py)
both do it only with what is here. A viewer that is given places from its first moment is made in places.py, by the
same rules."""
from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from . import names
from .auth import LIMITED, ROLES, AuthStore, forget_limit, forget_step
from .places import Guard, Limits, Records, new_name, same
from .secondstep import SecondStep
from .tokens import MADE_BY, STATE

Record = Callable[[Records], None]


class Accounts:
    """`guard`, `record`, `seen` and `rehearse` are those of `Limits.change`. ValueError: it is refused, and nothing is
    changed; the message is fit to show."""
    def __init__(self, auth: AuthStore):
        self.auth = auth

    def listed(self) -> tuple[str, list[dict]]:
        """As `SecondStep.accounts`, each with `seen`, all of one moment."""
        with self.auth._db() as db:
            db.execute("BEGIN")
            rule, accounts = SecondStep(self.auth).accounts(db)
            seen = Limits(self.auth).seen(db)
        return rule, [{**a, "seen": seen[a["name"]]} for a in accounts]

    @contextmanager
    def _writing(self, guard: Guard, rehearse: bool) -> Iterator[sqlite3.Connection]:
        """One transaction, begun before the first look. A rehearsal does everything, and takes it back."""
        with self.auth._db() as db:
            db.execute("BEGIN IMMEDIATE")
            guard(db)
            yield db
            if rehearse:
                db.rollback()

    @staticmethod
    def _role(db: sqlite3.Connection, name: str, seen: str | None) -> str:
        same(db, name, seen)
        row = db.execute("SELECT role FROM users WHERE name=?", (name,)).fetchone()
        if not row:
            raise ValueError("there is no account of this name")
        return row[0]

    @staticmethod
    def _an_admin_stays(db: sqlite3.Connection, name: str) -> None:
        """An admin who asks is never the one who goes, so on the page one always stays. This is for the command. A
        limited account is no viewer only if an older version made it one of the others, and then nobody can sign in."""
        # the sign-in cuts off a name that is longer, as an older command could make one
        admins = [n for (n,) in db.execute(f"SELECT name FROM users u WHERE role='admin' AND NOT {LIMITED} "
                                           "AND length(name)<=?", (names.LONGEST,))]
        if admins == [name]:
            raise ValueError(f"{name} is the only admin who can sign in. Make another one first")

    def make(self, name: str, password: str, role: str, *, limited: bool = False, given: bool = True,
             alike: bool = False, rehearse: bool = False, guard: Guard = lambda db: None,
             record: Record = lambda records: None) -> None:
        """`limited`: a viewer that sees no place yet. `given`: see `AuthStore.set_user`. `alike`: see `new_name`."""
        with self._writing(guard, rehearse) as db:
            new_name(db, name, alike=alike)
            self.auth.set_user(name, password, role, limited=limited, db=db, given=given)
            if not rehearse:
                record([("account.added", {"user": name, "role": role, **({"limited": True} if limited else {}),
                                           **({"given": True} if given else {})})])

    def password(self, name: str, password: str, *, role: str | None = None, limited: bool = False,
                 given: bool = True, seen: str | None = None, rehearse: bool = False,
                 guard: Guard = lambda db: None, record: Record = lambda records: None) -> None:
        """A new password, for the command also with another role or limited from now on. The places and the second step
        stay. All sessions end, and the tokens that the account made."""
        with self._writing(guard, rehearse) as db:
            was = self._role(db, name, seen)
            role = role or was
            if role != "admin":
                self._an_admin_stays(db, name)
            first = limited and not self.auth._limited(db, name)
            self.auth.set_user(name, password, role, limited=limited, db=db, given=given)
            if not rehearse:
                record([*([("account.role", {"user": name, "role": role, "was": was})] if role != was else []),
                    ("account.password", {"user": name, "role": role, **({"given": True} if given else {})}),
                    *([("account.limited", {"user": name})] if first else [])])

    def role(self, name: str, role: str, *, seen: str | None = None, rehearse: bool = False,
             guard: Guard = lambda db: None, record: Record = lambda records: None) -> None:
        """Another role, with the password it has. All sessions end, and the tokens that the account made."""
        if role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        with self._writing(guard, rehearse) as db:
            was = self._role(db, name, seen)
            if role == was:
                raise ValueError(f"{name} is {role} already: nothing was changed")
            if role != "viewer" and self.auth._limited(db, name):
                raise ValueError("only a viewer can be limited to places: take the limit away first")
            self._an_admin_stays(db, name)
            db.execute("UPDATE users SET role=? WHERE name=?", (role, name))
            db.execute("DELETE FROM sessions WHERE name=?", (name,))
            db.execute("DELETE FROM second_step_started WHERE name=?", (name,))
            # the password is the same, so without this they would be good again once the account is admin again
            db.execute("UPDATE tokens SET maker_salt=x'' WHERE maker=?", (name,))
            if not rehearse:
                record([("account.role", {"user": name, "role": role, "was": was})])

    def delete(self, name: str, *, seen: str | None = None, rehearse: bool = False,
               guard: Guard = lambda db: None, record: Record = lambda records: None) -> None:
        """With its sessions, tokens, places and second step: an account made anew under the name has none of them."""
        with self._writing(guard, rehearse) as db:
            self._role(db, name, seen)
            self._an_admin_stays(db, name)
            self.auth.delete_user(name, db)
            if not rehearse:
                record([("account.deleted", {"user": name})])

    def sign_out(self, name: str, *, rehearse: bool = False, guard: Guard = lambda db: None,
                 record: Record = lambda records: None) -> None:
        """Ends every session of the account. Without `seen`: whatever was changed since, this does no harm."""
        with self._writing(guard, rehearse) as db:
            self._role(db, name, None)
            ended = self.auth.logout_everywhere(name, db)
            db.execute("DELETE FROM second_step_started WHERE name=?", (name,))  # those sessions had begun
            if not rehearse:
                record([("account.signed_out", {"user": name, "sessions": ended})])

    def only_admin(self, name: str, password: str, *, record: Record = lambda records: None) -> dict:
        """For the day on which a password was stolen, from the command only: after this one transaction nothing that
        anybody knew or had opens anything but `password`, and no request that is under way can change that, because
        each looks at its session again as it writes. `name`, new or not, is an admin that sees everything, without a
        second step (a thief may have set it), and nobody has to have one. Every other account keeps its role, places
        and second step, and waits for an admin to give it a password. Returns how many `accounts` wait, and how many
        `sessions` and `tokens` ended; if the account was not there, `new` and the names that look `alike`."""
        if len(name) > names.LONGEST:  # an older command could make one
            raise ValueError(f"nobody can sign in with a name of more than {names.LONGEST} characters. Take another")
        with self._writing(lambda db: None, False) as db:
            now = time.time()
            there = {n for (n,) in db.execute("SELECT name FROM users")}
            if not there:
                raise ValueError("there are no accounts in this file, so nobody can be shut out. Is it the right one? "
                                 "`add NAME --role admin` makes the first admin")
            if name not in there:
                new_name(db, name, alike=True)
            ended = {"sessions": db.execute("SELECT count(*) FROM sessions WHERE expires>?", (now,)).fetchone()[0],
                     "tokens": [s for (s,) in db.execute(f"SELECT {STATE} FROM {MADE_BY}", {"now": now})
                                ].count("active")}
            forget_step(db, name)
            forget_limit(db, name)
            self.auth.set_user(name, password, "admin", db=db)
            others = [n for (n,) in db.execute("SELECT name FROM users WHERE name<>?", (name,))]
            for other in others:
                salt = os.urandom(16)
                # a limited one stays readable, and one that is shut or damaged stays that
                db.execute("UPDATE limited SET salt=? WHERE name=? AND salt=(SELECT salt FROM users WHERE name=?)",
                           (salt, other, other))
                db.execute("UPDATE users SET salt=?, hash=? WHERE name=?", (salt, os.urandom(32), other))  # of nothing
                db.execute("INSERT OR REPLACE INTO given_passwords VALUES (?,?)", (other, salt))
            db.execute("DELETE FROM sessions")
            db.execute("DELETE FROM stepped")
            db.execute("DELETE FROM second_step_started")
            db.execute("DELETE FROM failures")  # nobody's wrong tries keep this admin out
            db.execute("UPDATE tokens SET maker_salt=x''")
            db.execute("INSERT OR REPLACE INTO sign_in_rules VALUES ('second_step', 'nobody')")
            done = {"accounts": len(others), **ended, **({} if name in there else {"new": True})}
            record([("account.only_admin", {"user": name, **done})])
        return {**done, "alike": [] if name in there else [n for n in others if names.look(n) == names.look(name)]}

    def own(self, name: str, password: str, session: str, *, record: Record = lambda records: None) -> str | None:
        """See `AuthStore.renew`."""
        with self._writing(lambda db: None, False) as db:
            token = self.auth.renew(db, name, password, session)
            if token:
                record([("auth.password_changed", {"user": name})])
        return token
