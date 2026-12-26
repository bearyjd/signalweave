"""What an admin asks of the helper on the server, and what it answers (ADR-0043, experimental).

Two records in the settings: `server_request`, written here, which the helper of scripts/server_helper.py reads every
15 seconds, and `server_helper`, which it writes. Nothing here can start or stop anything, and the helper takes nothing
from a request but one of three words and a number. There is one request at a time, so there is no list to fill.

Both records come back with an older copy of the database. A request is good for ten minutes and the helper remembers
those that it has seen; a report counts for three minutes."""
from __future__ import annotations

import json
import re
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

REQUEST_KEY, HELPER_KEY = "server_request", "server_helper"
ACTIONS = ("backup", "upgrade", "back")
COMMANDS = ("backup", "upgrade", "rollback")  # of scripts/server_upkeep.py, also typed at the server
RESULTS = ("done", "refused", "not_done", "went_back", "needs_person")
REASONS = ("limit", "full", "space", "target", "late", "changed", "other_version", "image_gone", "broker_gone",
           "stopped", "missing", "data", "unfinished", "failed", "unhealthy", "interrupted", "unwritten")
OPEN = timedelta(minutes=10)    # as in the helper: then nobody carries it out any more
FRESH = timedelta(minutes=3)    # a helper that runs says so every minute
STAMP = "%Y-%m-%dT%H:%M:%SZ"
IDENT, VERSION = re.compile("[0-9a-f]{32}"), re.compile(r"[0-9A-Za-z._-]{1,64}")
PROJECT = re.compile(r"[a-z][a-z0-9_-]{0,40}")


class NotNow(Exception):
    """The message is for the person who asks."""


def _time(value: Any) -> datetime:
    return datetime.strptime(value, STAMP).replace(tzinfo=timezone.utc)


def _is(value: Any, form: re.Pattern | tuple) -> Any:
    if not isinstance(value, str) or not (value in form if isinstance(form, tuple) else form.fullmatch(value)):
        raise ValueError
    return value


def _count(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 9999:
        raise ValueError
    return value


def _stamp(value: Any) -> str:
    _time(value)
    return value


def _or_none(value: Any, read: Callable[[Any], Any]) -> Any:
    return None if value is None else read(value)


def _report(raw: Any) -> dict[str, Any]:
    """The helper's report, field by field and in no other form, or ValueError, KeyError, TypeError: whoever can write
    to the database can write this too, so it is shown and never acted upon."""
    got = json.loads(raw)
    if got["v"] != 1:
        raise ValueError
    return {
        "at": _stamp(got["at"]), "project": _is(got["project"], PROJECT), "person": got["person"] is True,
        "open": _or_none(got["open"], lambda c: _is(c, COMMANDS)),
        "doing": _or_none(got["doing"], lambda d: {"id": _is(d["id"], IDENT), "action": _is(d["action"], ACTIONS)}),
        "offer": _or_none(got["offer"], lambda o: {
            "id": _is(o["id"], IDENT), "version": _is(o["version"], VERSION),
            "why": _or_none(o["why"], lambda w: _is(w, REASONS))}),
        "back": _or_none(got["back"], lambda b: {
            "id": _is(b["id"], IDENT), "version": _is(b["version"], VERSION), "until": _stamp(b["until"]),
            "why": _or_none(b["why"], lambda w: _is(w, REASONS))}),
        "free_from": {k: _or_none(got["free_from"][k], _stamp) for k in ("backup", "change")},
        "backups": _count(got["backups"]), "most": _count(got["most"]),
        "last": _or_none(got["last"], lambda r: {
            "id": _is(r["id"], IDENT), "action": _is(r["action"], ACTIONS), "result": _is(r["result"], RESULTS),
            "reason": _or_none(r["reason"], lambda w: _is(w, REASONS)), "at": _stamp(r["at"]),
            "lost": r["lost"] is True})}


class ServerHelper:
    def __init__(self, core):
        self.core = core

        self.possible = core.storage.name == "sqlite"  # scripts/server_upkeep.py knows no other

    def _raw(self, key: str) -> Any:
        """As bytes from SQLite, which would fail as a whole on text that is not UTF-8."""
        column = "CAST(value AS BLOB)" if self.possible else "value"
        row = self.core.db.execute(f"SELECT {column} FROM settings WHERE key=?", (key,)).fetchone()
        return row[0].decode(errors="replace") if row and isinstance(row[0], bytes) else row[0] if row else None

    def helper(self) -> dict[str, Any] | None:
        try:
            return _report(self._raw(HELPER_KEY) or "null")
        except (ValueError, KeyError, TypeError, RecursionError):
            return None

    def request(self) -> dict[str, Any] | None:
        try:
            got = json.loads(self._raw(REQUEST_KEY) or "null")
            return {"id": _is(got["id"], IDENT), "action": _is(got["action"], ACTIONS), "asked": _stamp(got["asked"])}
        except (ValueError, KeyError, TypeError, RecursionError):
            return None

    def view(self, now: datetime) -> dict[str, Any]:
        """`possible`: whether there can be a helper with this database. `runs`: whether it was heard of lately.
        `request`: the last one, `waiting` until the helper takes it up, says how it ended, or it is too old."""
        helper, request = self.helper(), self.request()
        runs = bool(helper) and abs(now - _time(helper["at"])) < FRESH
        if request:
            answered = helper and helper["last"] and helper["last"]["id"] == request["id"]
            taken = helper and helper["doing"] and helper["doing"]["id"] == request["id"]
            old = not timedelta(minutes=-1) <= now - _time(request["asked"]) < OPEN
            request = request | {"state": "answered" if answered else "taken" if taken else "expired" if old
                                 else "waiting"}
        return {"possible": self.possible, "runs": runs, "helper": helper, "request": request}

    def refuse(self, action: Any, target: Any, now: datetime) -> None:
        """What can be known here speaks against it. The helper looks at all of it again, and at more."""
        if action not in ACTIONS or not isinstance(target, str):
            raise ValueError("unknown action")
        seen = self.view(now)
        helper, request = seen["helper"], seen["request"]
        if not seen["runs"]:
            raise NotNow("The helper on the server does not run, or is not installed.")
        if helper["doing"] or request and request["state"] in ("waiting", "taken"):
            raise NotNow("Something was asked for already. Wait until it is done.")
        if helper["person"]:
            raise NotNow("Somebody has to look at the server first.")
        free = helper["free_from"]["backup" if action == "backup" else "change"]
        if free and now < _time(free):
            raise NotNow("That was done a short time ago. It is possible again later.")
        if action == "backup" and helper["backups"] >= helper["most"]:
            raise NotNow("There are too many backups that the helper made. Move or delete some on the server.")
        there = {"backup": {"id": "", "why": None}, "upgrade": helper["offer"], "back": helper["back"]}[action]
        if not there or there["id"] != target or there.get("why"):
            raise NotNow("The server has other versions now. Look again.")

    def ask(self, action: Any, target: Any, now: datetime, actor: str,
            guard: Callable[[], None] = lambda: None) -> str:
        """Write the request with its audit record. `guard` is called inside the transaction and may raise."""
        ident = secrets.token_hex(16)
        with self.core.db:
            self.core.storage.begin_write("audit")
            self.refuse(action, target, now)
            guard()
            helper = self.helper()
            there = {"backup": {}, "upgrade": helper["offer"], "back": helper["back"]}[action]
            self.core.db.execute(self.core.storage.upsert_setting_sql, (REQUEST_KEY, json.dumps(
                {"id": ident, "action": action, "target": target, "asked": now.strftime(STAMP)}, sort_keys=True)))
            self.core._audit_row(now, "server.request", {"request": ident, "action": action, "actor": actor} | (
                {"version": there["version"]} if there else {}))
        return ident
