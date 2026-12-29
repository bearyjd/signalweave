"""Manage local accounts: python -m signalweave_api.users add NAME --role admin
The password is prompted for, or read from stdin when it is not a terminal. For a name that exists this is a new
password, and the role stays unless --role is given. With --given the person has to choose another at the next sign-in.
What may be done is the same as in the dashboard (accounts.py, ADR-0042); `delete NAME` deletes an account.
`only-admin NAME` is for the day on which a password was stolen: NAME gets a new password and is the only one who can
sign in, until it gives the others new ones (docs/DEPLOYMENT.md, After an admin's password was stolen).
`tokens` lists the API tokens, `revoke-token ID` ends one.
`second-step-off NAME` lets somebody in again who lost the phone, `second-step-rule nobody` stops asking for a second
step, and `second-steps` lists who has one.
`places NAME` says which zones and lines a limited account sees, `--add NODE SENSOR PLACE` gives it one (and limits a
viewer that was not), `--remove` takes one away, `--limited` only limits it, and `--unlimited` ends that (ADR-0041)."""
from __future__ import annotations

import argparse
import contextlib
import getpass
import os
import shlex
import sqlite3
import sys
from datetime import datetime, timezone

from . import names
from .accounts import Accounts
from .auth import EVERYWHERE, ROLES, AuthStore
from .places import Limits, NotShown, Place, Records, a_role, records
from .secondstep import RULES, SecondStep
from .tokens import Tokens


def write(core: str, *records: tuple[str, dict]) -> None:
    """The audit records as they are, into the events database if it is there."""
    if "://" not in core and not os.path.isfile(core):
        raise FileNotFoundError(core)
    from signalweave_core import CoreService
    c = CoreService(core, backfill=False)
    try:
        first, *more = records
        c.audit(datetime.now(timezone.utc), *first, *more)
    finally:
        c.close()


def revoked_record(tokens: Tokens, core: str) -> str:
    """Writes what the audit log does not have yet of revocations, each with who did it. What fails is kept with the
    accounts, and the API writes it when it can."""
    try:
        tokens.tell(lambda detail: write(core, ("token.revoked", detail)))
    except KeyboardInterrupt:  # it can wait 10 seconds for that database
        return "Stopped before the audit log had it. The API writes it while it runs."
    except Exception as exc:  # noqa: BLE001 - whatever is wrong with it, the token is revoked
        return f"This is not in the audit log yet ({type(exc).__name__}). The API writes it when it can."
    return "The audit log has a record of it."


def recorded(core: str, *records: tuple[str, dict]) -> str:
    """Writes audit records from here, if the events database is there. What was done stands either way: this command
    is for the day on which nothing else works."""
    try:
        write(core, *((kind, {**detail, "by": names.THE_COMMAND}) for kind, detail in records))
    except KeyboardInterrupt:  # it can wait 10 seconds for that database
        return "Stopped before the audit log had it, so perhaps it is not there. The change is made."
    except Exception as exc:  # noqa: BLE001 - whatever is wrong with it, the change is made
        return f"This is not in the audit log ({type(exc).__name__})."
    return f"The audit log has {'a record' if len(records) == 1 else f'{len(records)} records'} of it."


def shown_now(core: str) -> set[Place]:
    """The zones and lines that viewers may see now: only those can be given, so nothing mistyped waits to come true."""
    if "://" not in core and not os.path.isfile(core):
        raise FileNotFoundError(core)
    from signalweave_core import CoreService
    from signalweave_core.alertrules import AlertRules
    from signalweave_core.attention import reference
    c = CoreService(core, backfill=False)
    try:
        return AlertRules(c).zones_shown(reference(c, datetime.now(timezone.utc)))
    finally:
        c.close()


def lines(places) -> list[str]:
    return ["  " + "  ".join(place) for place in sorted(places)] or ["  none"]


def user_of(store: AuthStore, name: str) -> dict | None:
    return next((u for u in SecondStep(store).accounts()[1] if u["name"] == name), None)


def change_places(store: AuthStore, a: argparse.Namespace) -> None:
    if not (user := user_of(store, a.name)):
        sys.exit("there is no account of this name")
    limits, add, remove = Limits(store), {tuple(p) for p in a.add}, {tuple(p) for p in a.remove}
    if a.unlimited:
        if add or remove or a.limited:
            sys.exit("--unlimited goes alone")
        try:
            if not limits.lift(a.name):
                sys.exit(f"{a.name} is not limited")
        except ValueError as exc:
            sys.exit(str(exc))
        sees = "viewers see again" if user["role"] == "viewer" else f"{a_role(user['role'])} sees"
        print(f"{a.name} sees all that {sees}, and is signed out.",
              recorded(a.core_db, ("account.unlimited", {"user": a.name})))
        return
    try:
        shown = shown_now(a.core_db)
    except Exception as exc:  # noqa: BLE001 - to take a place away nothing has to be known of the zones
        if add:
            sys.exit(f"The zones and lines could not be read ({type(exc).__name__}). Nothing was changed.")
        shown = None
    if add or remove or a.limited:
        try:
            done = records(a.name, *limits.change(a.name, add, remove, shown=shown))
        except NotShown as exc:
            print("Nothing was changed. No viewer is shown now:", *lines(exc.places), "These can be given:",
                  *lines(shown), sep="\n", file=sys.stderr)
            sys.exit(1)
        except ValueError as exc:
            sys.exit(str(exc))
        print(f"{a.name} is signed out. {recorded(a.core_db, *done)}" if done else
              "It is so already. Nothing was changed.")
    given = store.places_of(a.name)
    if user.get("shut"):
        print(limits.trouble(a.name))
    if given == EVERYWHERE:
        print(f"{a.name} is not limited.")
    elif shown is None:
        print(f"{a.name} was given:", *lines(given), sep="\n")
    else:
        print(f"{a.name} sees only:", *lines(given & shown), sep="\n")
        if given - shown:
            print("Given, but not shown to any viewer now:", *lines(given - shown), sep="\n")
    if shown is None:
        print("What viewers are shown now could not be read, so it was not checked.", file=sys.stderr)
        if not (add or remove or a.limited):  # else what was asked for is done
            sys.exit(1)
    elif user["role"] != "viewer":
        print("Only a viewer can be limited to places.")
    elif rest := shown - (set() if given == EVERYWHERE else given):
        print("These can be given:" if given == EVERYWHERE else "Not given:", *lines(rest), sep="\n")


def new_password(twice: bool = False) -> str:
    """Asked for here, or one line of what comes in."""
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\n")
    password = getpass.getpass("New password: " if twice else "Password: ")
    if twice and getpass.getpass("The same again: ") != password:
        sys.exit("The two passwords are not the same. Nothing was changed.")
    return password


def only_admin(store: AuthStore, a: argparse.Namespace) -> None:
    if not user_of(store, a.name) and not names.allowed(a.name):
        sys.exit(names.RULE)
    done: Records = []
    try:
        n = Accounts(store).only_admin(a.name, new_password(twice=True), record=done.extend)
    except ValueError as exc:
        sys.exit(f"{exc}. Nothing was changed.")
    said = []
    if n.get("new"):
        alike = " and ".join(n["alike"])
        said.append(f"ATTENTION: there was no account {a.name}, so it was made now. "
                    + (f"Its name looks like that of {alike}, shut out like all others. " if alike else "")
                    + "If you meant another one, do this again with its name.")
    said += [f"{a.name} is an admin with the new password, and the only one who can sign in. It sees everything and "
             "has no second step, and nobody has to have one now.",
             f"The other accounts ({n['accounts']}) keep their roles and places. Nobody can sign in to them until you "
             "give them new passwords.",
             f"All sessions ({n['sessions']}) and API tokens ({n['tokens']}) have ended."]
    with contextlib.suppress(OSError):  # nobody reads it any more: the record is needed all the more
        print(*said, sep="\n", flush=True)  # it is done, and the record can take a while
    print(recorded(a.core_db, *done),
          f"Next: sign in as {a.name}, delete the accounts that you do not know, compare the roles and places of the "
          "others, and give them new passwords. The same here: `second-steps` lists the accounts, `delete NAME`, "
          "`add NAME --given`.", sep="\n")


def main() -> None:
    try:
        run()
    except sqlite3.Error as exc:
        if "locked" in str(exc):
            sys.exit("The accounts are in use by something else and could not be written for some seconds. Nothing was "
                     "changed. Do it again. If it goes on, restart the container of the dashboard and do it at once")
        sys.exit(f"The accounts could not be read or written ({exc}). Nothing was changed. Is the disk full or "
                 "read-only, and does this account of the system own the file?")
    except LookupError:  # another command deleted it just now
        sys.exit("there is no account of this name any more")


def run() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["add", "delete", "only-admin", "tokens", "revoke-token", "second-steps",
                                       "second-step-off", "second-step-rule", "places"])
    ap.add_argument("name", nargs="?", help=f"the account, the id of the token, or who needs a second step: "
                                            f"{', '.join(RULES)}")
    ap.add_argument("--role", choices=ROLES, help="for `add`; a new account is a viewer without it")
    for way in ("--add", "--remove"):
        ap.add_argument(way, nargs=3, action="append", default=[], metavar=("NODE", "SENSOR", "PLACE"),
                        help="for `places`; may be given more than once")
    ap.add_argument("--limited", action="store_true", help="for `add` and `places`: a viewer that sees only places it "
                                                           "is given, none at first")
    ap.add_argument("--given", action="store_true", help="for `add`: somebody else knows the password, so the person "
                                                         "has to choose another at the next sign-in")
    ap.add_argument("--unlimited", action="store_true", help="for `places`: it sees all that viewers see")
    ap.add_argument("--db", default=os.environ.get("SW_AUTH_DB", "/data/auth.db"))
    ap.add_argument("--core-db", default=os.environ.get("SW_DB_PATH", "/data/core.db"), help="for the audit record")
    a = ap.parse_args()
    if not a.name and a.action not in ("tokens", "second-steps"):
        ap.error(f"{a.action} needs a name or an id")
    if a.action != "places" and (a.add or a.remove or a.unlimited or a.limited and a.action != "add"):
        ap.error("--add, --remove, --limited and --unlimited are for `places`")
    if (a.given or a.role) and a.action != "add":
        ap.error("--given and --role are for `add`")
    store = AuthStore(a.db)
    if a.action == "only-admin":
        only_admin(store, a)
        return
    if a.action == "places":
        change_places(store, a)
        return
    if a.action == "tokens":
        for t in Tokens(store).listed():
            print(f"{t['id']}  {t['state']:13}  {t['view']}{', single events' if t['events'] else ''}"
                  f"{', places: ' + str(len(t['places'])) if t['places'] else ''}  {t['name']}  "
                  f"by {t['maker']}, ends {datetime.fromtimestamp(t['expires'], timezone.utc):%Y-%m-%d}")
        return
    if a.action == "revoke-token":
        tokens = Tokens(store)
        ended = tokens.revoke(a.name, by=names.THE_COMMAND)
        if ended is None:
            sys.exit("there is no token with this id")
        mine = bool(ended) or tokens.untold(a.name)  # else: written long ago, or revoked by a version that wrote none
        said = revoked_record(tokens, a.core_db)  # those of other tokens too
        print("The token is revoked." if ended else "The token was revoked before.", *[said] if mine else [])
        return
    if a.action == "second-steps":
        rule, listed = SecondStep(store).accounts()
        print(f"needed by: {rule}")
        for account in listed:
            print(f"{'on ' if account['on'] else 'off'}  {account['role']:8}  {shlex.quote(account['name'])}"
                  f"{'  (nobody can sign in: see `places`)' if account.get('shut') else ''}")
        return
    if a.action == "second-step-off":
        if not SecondStep(store).reset(a.name):
            sys.exit("no account of this name has a second step")
        print("The second step is off, and the account is signed out.",
              recorded(a.core_db, ("auth.second_step_reset", {"user": a.name})))
        return
    if a.action == "second-step-rule":
        if a.name not in RULES:
            ap.error(f"second-step-rule needs one of {', '.join(RULES)}")
        SecondStep(store).set_rule(a.name)
        print(f"A second step is needed by: {a.name}.",
              recorded(a.core_db, ("auth.second_step_rule", {"rule": a.name})))
        return
    if a.action == "delete":
        done: Records = []
        try:
            Accounts(store).delete(a.name, record=done.extend)
        except ValueError as exc:
            sys.exit(str(exc))
        print(f"{a.name} is deleted.", recorded(a.core_db, *done))
        return
    was, done = (user_of(store, a.name) or {}).get("role"), []
    if not was and not names.allowed(a.name):  # one that is there still gets its password
        sys.exit(names.RULE)
    password = new_password()
    how = {"limited": a.limited, "given": a.given, "record": done.extend}
    try:
        if was:
            Accounts(store).password(a.name, password, role=a.role, **how)
        else:
            Accounts(store).make(a.name, password, a.role or "viewer", alike=True, **how)
    except ValueError as exc:
        sys.exit(str(exc))
    role, given, changed = done[0][1]["role"], store.places_of(a.name), done[0][1].get("was")
    print(f"{'New password for' if was else 'New account'} {a.name}, role {role}"
          f"{f' (was {changed})' if changed else ''}"
          f"{'' if given == EVERYWHERE else ', sees only the places it is given'}.", recorded(a.core_db, *done))
    with store._db() as db:
        if not was and (other := names.like(db, a.name)):
            print(f"There is also an account {other}: one could be taken for the other.")
    if given and given != EVERYWHERE:
        print("It has these, from before. Take away what this person is not to see:", *lines(given), sep="\n")


if __name__ == "__main__":
    main()
