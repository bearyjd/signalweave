"""Manage local accounts: python -m signalweave_api.users add NAME --role admin
The password is prompted for, or read from stdin when it is not a terminal. For a name that exists this is a new
password, and the role stays unless --role is given.
`tokens` lists the API tokens, `revoke-token ID` ends one.
`second-step-off NAME` lets somebody in again who lost the phone, `second-step-rule nobody` stops asking for a second
step, and `second-steps` lists who has one.
`places NAME` says which zones and lines a limited account sees, `--add NODE SENSOR PLACE` gives it one (and limits a
viewer that was not), `--remove` takes one away, `--limited` only limits it, and `--unlimited` ends that (ADR-0041)."""
from __future__ import annotations

import argparse
import getpass
import os
import sqlite3
import sys
from datetime import datetime, timezone

from signalweave_events.privacy import redact

from .auth import EVERYWHERE, ROLES, AuthStore
from .places import Limits, Place
from .secondstep import RULES, SecondStep
from .tokens import Tokens


def recorded(core: str, *records: tuple[str, dict]) -> str:
    """Writes audit records from here, if the events database is there. What was done stands either way: this command
    is for the day on which nothing else works."""
    try:
        if "://" not in core and not os.path.isfile(core):
            raise FileNotFoundError
        from signalweave_core import CoreService
        c = CoreService(core, backfill=False)
        try:
            for kind, detail in records:
                c.audit(datetime.now(timezone.utc), kind, {**detail, "by": "a command on the server"})
        finally:
            c.close()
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


def a_role(role: str) -> str:
    return f"{'a' if role == 'viewer' else 'an'} {role}"


def remedy(name: str, role: str) -> str:
    again = f"add {name}{'' if role == 'viewer' else ' --role viewer'}"
    return (f"Nobody can sign in as {name}: an older version, which knows no limits, set its password, or deleted the "
            "account and made it anew. If this is still the person that the places were given to, set a new password "
            f"with `{again}`. If the account may see all that {a_role(role)} sees, "
            f"`places {name} --unlimited` lets it in with the password it has now.")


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
    if shown is not None and (unknown := add - shown):
        print("Nothing was changed. No viewer is shown now:", *lines(unknown), "These can be given:", *lines(shown),
              sep="\n", file=sys.stderr)
        sys.exit(1)
    if add or remove or a.limited:
        try:
            first, new, gone = limits.change(a.name, add, remove)
        except ValueError as exc:
            sys.exit(str(exc))
        records = [(kind, {"user": a.name, **detail}) for kind, detail in (
            ("account.limited", {}), ("account.places", {
                key: ["/".join(map(redact, place)) for place in sorted(places)]
                for key, places in (("added", new), ("taken", gone)) if places}))
                if (first if kind == "account.limited" else new or gone)]
        print(f"{a.name} is signed out. {recorded(a.core_db, *records)}" if records else
              "It is so already. Nothing was changed.")
    given = store.places_of(a.name)
    if user.get("shut"):
        try:
            limits.check(a.name)
            print(remedy(a.name, user["role"]))
        except ValueError as exc:
            print(f"Nobody can sign in as {a.name}. {exc}.")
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


def main() -> None:
    try:
        run()
    except sqlite3.Error as exc:
        sys.exit(f"The accounts could not be read or written ({exc}). Nothing was changed. Is the disk full or "
                 "read-only, and does this account of the system own the file?")
    except LookupError:  # another command deleted it just now
        sys.exit("there is no account of this name any more")


def run() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["add", "delete", "tokens", "revoke-token", "second-steps", "second-step-off",
                                       "second-step-rule", "places"])
    ap.add_argument("name", nargs="?", help=f"the account, the id of the token, or who needs a second step: "
                                            f"{', '.join(RULES)}")
    ap.add_argument("--role", choices=ROLES, help="for `add`; a new account is a viewer without it")
    for way in ("--add", "--remove"):
        ap.add_argument(way, nargs=3, action="append", default=[], metavar=("NODE", "SENSOR", "PLACE"),
                        help="for `places`; may be given more than once")
    ap.add_argument("--limited", action="store_true", help="for `add` and `places`: a viewer that sees only places it "
                                                           "is given, none at first")
    ap.add_argument("--unlimited", action="store_true", help="for `places`: it sees all that viewers see")
    ap.add_argument("--db", default=os.environ.get("SW_AUTH_DB", "/data/auth.db"))
    ap.add_argument("--core-db", default=os.environ.get("SW_DB_PATH", "/data/core.db"), help="for the audit record")
    a = ap.parse_args()
    if not a.name and a.action not in ("tokens", "second-steps"):
        ap.error(f"{a.action} needs a name or an id")
    if a.action != "places" and (a.add or a.remove or a.unlimited or a.limited and a.action != "add"):
        ap.error("--add, --remove, --limited and --unlimited are for `places`")
    store = AuthStore(a.db)
    if a.action == "places":
        change_places(store, a)
        return
    if a.action == "tokens":
        for t in Tokens(store).listed():
            print(f"{t['id']}  {t['state']:13}  {t['view']}{', single events' if t['events'] else ''}  {t['name']}  "
                  f"by {t['maker']}, ends {datetime.fromtimestamp(t['expires'], timezone.utc):%Y-%m-%d}")
        return
    if a.action == "revoke-token":
        if Tokens(store).revoke(a.name) is None:
            sys.exit("there is no token with this id")
        return
    if a.action == "second-steps":
        rule, listed = SecondStep(store).accounts()
        print(f"needed by: {rule}")
        for account in listed:
            print(f"{'on ' if account['on'] else 'off'}  {account['role']:8}  {account['name']}"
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
        if store.password_of(a.name) is None:
            sys.exit("there is no account of this name")
        store.delete_user(a.name)
        print(f"{a.name} is deleted.", recorded(a.core_db, ("account.deleted", {"user": a.name})))
        return
    password = getpass.getpass() if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
    before = user_of(store, a.name) or {}
    was = before.get("role")
    role = a.role or was or "viewer"
    try:
        store.set_user(a.name, password, role, limited=a.limited)
    except ValueError as exc:
        sys.exit(str(exc))
    given, changed = store.places_of(a.name), was not in (None, role)
    records = [("account.role" if changed else "account.password" if was else "account.added", {
        "user": a.name, "role": role, **({"was": was} if changed else {}),
        **({"limited": True} if a.limited and not was else {})})]
    if a.limited and was and "places" not in before:
        records.append(("account.limited", {"user": a.name}))
    print(f"{'New password for' if was else 'New account'} {a.name}, role {role}"
          f"{f' (was {was})' if changed else ''}"
          f"{'' if given == EVERYWHERE else ', sees only the places it is given'}.", recorded(a.core_db, *records))
    if given and given != EVERYWHERE:
        print("It has these, from before. Take away what this person is not to see:", *lines(given), sep="\n")


if __name__ == "__main__":
    main()
