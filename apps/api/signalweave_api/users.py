"""Manage local accounts: python -m signalweave_api.users add NAME --role admin
The password is prompted for, or read from stdin when it is not a terminal."""
from __future__ import annotations

import argparse
import getpass
import os
import sys

from .auth import ROLES, AuthStore


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["add", "delete"])
    ap.add_argument("name")
    ap.add_argument("--role", choices=ROLES, default="viewer")
    ap.add_argument("--db", default=os.environ.get("SW_AUTH_DB", "/data/auth.db"))
    a = ap.parse_args()
    store = AuthStore(a.db)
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
