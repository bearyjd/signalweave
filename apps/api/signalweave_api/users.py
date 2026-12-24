"""Manage local accounts: python -m signalweave_api.users add NAME --role admin
The password is prompted for, or read from stdin when it is not a terminal. For a name that exists this is a new
password, and the role stays unless --role is given.
`tokens` lists the API tokens, `revoke-token ID` ends one.
`second-step-off NAME` lets somebody in again who lost the phone, `second-step-rule nobody` stops asking for a second
step, and `second-steps` lists who has one."""
from __future__ import annotations

import argparse
import getpass
import os
import sqlite3
import sys
from datetime import datetime, timezone

from .auth import ROLES, AuthStore
from .secondstep import RULES, SecondStep
from .tokens import Tokens


def recorded(core: str, kind: str, detail: dict) -> str:
    """Writes an audit record from here, if the events database is there. What was done stands either way: this command
    is for the day on which nothing else works."""
    try:
        if "://" not in core and not os.path.isfile(core):
            raise FileNotFoundError
        from signalweave_core import CoreService
        c = CoreService(core, backfill=False)
        try:
            c.audit(datetime.now(timezone.utc), kind, {**detail, "by": "a command on the server"})
        finally:
            c.close()
    except Exception as exc:  # noqa: BLE001 - whatever is wrong with it, the change is made
        return f"This is not in the audit log ({type(exc).__name__})."
    return "The audit log has a record of it."


def main() -> None:
    try:
        run()
    except sqlite3.Error as exc:
        sys.exit(f"The accounts could not be read or written ({exc}). Nothing was changed. Is the disk full or "
                 "read-only, and does this account of the system own the file?")


def run() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["add", "delete", "tokens", "revoke-token", "second-steps", "second-step-off",
                                       "second-step-rule"])
    ap.add_argument("name", nargs="?", help=f"the account, the id of the token, or who needs a second step: "
                                            f"{', '.join(RULES)}")
    ap.add_argument("--role", choices=ROLES, help="for `add`; a new account is a viewer without it")
    ap.add_argument("--db", default=os.environ.get("SW_AUTH_DB", "/data/auth.db"))
    ap.add_argument("--core-db", default=os.environ.get("SW_DB_PATH", "/data/core.db"), help="for the audit record")
    a = ap.parse_args()
    if not a.name and a.action not in ("tokens", "second-steps"):
        ap.error(f"{a.action} needs a name or an id")
    store = AuthStore(a.db)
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
            print(f"{'on ' if account['on'] else 'off'}  {account['role']:8}  {account['name']}")
        return
    if a.action == "second-step-off":
        if not SecondStep(store).reset(a.name):
            sys.exit("no account of this name has a second step")
        print("The second step is off, and the account is signed out.",
              recorded(a.core_db, "auth.second_step_reset", {"user": a.name}))
        return
    if a.action == "second-step-rule":
        if a.name not in RULES:
            ap.error(f"second-step-rule needs one of {', '.join(RULES)}")
        SecondStep(store).set_rule(a.name)
        print(f"A second step is needed by: {a.name}.", recorded(a.core_db, "auth.second_step_rule", {"rule": a.name}))
        return
    if a.action == "delete":
        store.delete_user(a.name)
        return
    password = getpass.getpass() if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
    was = next((u["role"] for u in SecondStep(store).accounts()[1] if u["name"] == a.name), None)
    role = a.role or was or "viewer"
    try:
        store.set_user(a.name, password, role)
    except ValueError as exc:
        sys.exit(str(exc))
    print(f"{'New password for' if was else 'New account'} {a.name}, role {role}"
          f"{f' (was {was})' if was not in (None, role) else ''}.")


if __name__ == "__main__":
    main()
