"""Manage local accounts: python -m signalweave_api.users add NAME --role admin
The password is prompted for, or read from stdin when it is not a terminal.
`tokens` lists the API tokens, `revoke-token ID` ends one."""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from datetime import datetime, timezone

from .auth import ROLES, AuthStore
from .tokens import Tokens


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["add", "delete", "tokens", "revoke-token"])
    ap.add_argument("name", nargs="?", help="the account, or the id of the token")
    ap.add_argument("--role", choices=ROLES, default="viewer")
    ap.add_argument("--db", default=os.environ.get("SW_AUTH_DB", "/data/auth.db"))
    a = ap.parse_args()
    if not a.name and a.action != "tokens":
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
    if a.action == "delete":
        store.delete_user(a.name)
        return
    password = getpass.getpass() if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
    try:
        store.set_user(a.name, password, a.role)
    except ValueError as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
