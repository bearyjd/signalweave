"""Owner-only manual journey journal. No dependency on the household event store or MQTT."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from signalweave_analytics.journey import Journey
from signalweave_events import format_ts, parse_ts

REPORTS = ("mark", "nearby", "travel", "distress")
CONTROLS = ("start", "pause", "resume", "end")
NEXT = {"idle": ("start",), "active": ("pause", "end"), "paused": ("resume", "end")}
STATE = {"start": "active", "resume": "active", "pause": "paused", "end": "idle"}
WINDOW = timedelta(hours=72)
BATCH = 64
LIMIT = 4096
RESERVE = 128


class Conflict(Exception):
    """A stale control, reused ID with different content, or full journal."""


def _stamp(at):
    # Fixed width for chronological SQLite comparisons, including fractional seconds.
    return at.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _account(db, name):
    return db.execute("SELECT name,salt FROM users WHERE name=? AND role='admin'", (name,)).fetchone()


def provision(path: Path, auth_path: Path | None = None, owner: str | None = None, *, rebind=False):
    """OS operator only. An unbound portable journal cannot be served by the API."""
    binding = None
    if auth_path is not None:
        with closing(sqlite3.connect(auth_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            binding = _account(db, owner)
        if not binding:
            raise ValueError("an existing admin is required")
    if rebind:
        with closing(_open(path)) as db, db:
            if not binding or db.execute("UPDATE binding SET salt=? WHERE name=?", (binding[1], owner)).rowcount != 1:
                raise ValueError("only the original owner can be rebound")
        return
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE binding(name TEXT PRIMARY KEY, salt BLOB NOT NULL);
            CREATE TABLE current(id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT, state TEXT, started TEXT);
            INSERT INTO current VALUES (1, NULL, 'idle', NULL);
            CREATE TABLE journal(id TEXT PRIMARY KEY, at TEXT NOT NULL, action TEXT NOT NULL,
                                 imported INTEGER NOT NULL);
            CREATE INDEX by_time ON journal(at);
            CREATE TABLE access(at TEXT PRIMARY KEY, reads INTEGER NOT NULL);
        """)
        if binding:
            db.execute("INSERT INTO binding VALUES (?,?)", binding)


def _open(path):
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise PermissionError("journal needs a private file")
    return sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=2)


def bound_session(journal, auth, token, name):
    with closing(auth._db()) as accounts, accounts:
        accounts.execute("BEGIN")
        binding = journal.execute("SELECT name,salt FROM binding").fetchone()
        return bool(binding and auth.session(token, accounts) == (name, "admin")
                    and _account(accounts, name) == binding)


def authorized(path, auth, token, name):
    if path is None:
        return False
    try:
        with closing(_open(path)) as journal:
            return bound_session(journal, auth, token, name)
    except (OSError, sqlite3.Error):
        return False


@contextmanager
def transaction(path, now):
    with closing(_open(path)) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        cutoff = _stamp(now - WINDOW)
        db.execute("DELETE FROM journal WHERE at<=?", (cutoff,))
        db.execute("DELETE FROM access WHERE at<=?", (cutoff,))
        # Additive migration for journals created before local GPS support.
        db.execute("""CREATE TABLE IF NOT EXISTS gps(
            id INTEGER PRIMARY KEY CHECK(id=1), armed INTEGER, departed INTEGER,
            segment INTEGER, last_fix TEXT, mode TEXT)""")
        db.execute("INSERT OR IGNORE INTO gps VALUES(1,1,0,0,NULL,NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS coverage(
            since TEXT PRIMARY KEY, until TEXT, segment INTEGER, mode TEXT)""")
        db.execute("CREATE INDEX IF NOT EXISTS coverage_until ON coverage(until)")
        db.execute("DELETE FROM coverage WHERE until<=?", (cutoff,))
        db.execute("UPDATE coverage SET since=? WHERE since<? AND until>?", (cutoff, cutoff, cutoff))
        db.execute("UPDATE gps SET last_fix=NULL,mode=NULL WHERE last_fix<=?", (cutoff,))
        yield db


def expire(path):
    with transaction(path, datetime.now(timezone.utc)):
        pass


def _id(value):
    if not isinstance(value, str) or uuid.UUID(value).version != 4 or str(uuid.UUID(value)) != value:
        raise ValueError("invalid request id")
    return value


def _current(db):
    return db.execute("SELECT revision,state FROM current WHERE id=1").fetchone()


def _write(db, key, action, when, imported):
    previous = db.execute("SELECT at,action FROM journal WHERE id=?", (_id(key),)).fetchone()
    if previous:
        if previous[1] != action or (imported and previous[0] != when):
            raise Conflict
        return False
    # A file import or a run of nearby scans must leave room for manual safety actions.
    ceiling = LIMIT - RESERVE if imported or action == "nearby" else LIMIT - int(action != "end")
    if db.execute("SELECT count(*) FROM journal").fetchone()[0] >= ceiling:
        raise Conflict
    db.execute("INSERT INTO journal VALUES (?,?,?,?)", (key, when, action, imported))
    return True


def apply(db, now, command):
    """One direct action or a private handoff of original, timestamped reports. All or nothing."""
    if set(command) == {"reports"}:
        rows = command["reports"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= BATCH:
            raise ValueError("invalid batch")
        saved = expired = 0
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"id", "at", "action"} or row["action"] not in REPORTS:
                raise ValueError("invalid report")
            if not isinstance(row["at"], str) or not row["at"].endswith("Z"):
                raise ValueError("expected UTC")
            at = parse_ts(row["at"])
            if format_ts(at) != row["at"] or at > now:
                raise ValueError("invalid time")
            if at <= now - WINDOW:
                expired += 1
                continue
            saved += _write(db, row["id"], row["action"], _stamp(at), True)
        return {"saved": saved, "expired": expired, "duplicates": len(rows) - saved - expired}
    action = command.get("action")
    if action in CONTROLS and set(command) == {"id", "action", "revision"}:
        previous = db.execute("SELECT action FROM journal WHERE id=?", (_id(command["id"]),)).fetchone()
        if previous == (action,):
            return {"saved": 0, "duplicates": 1}
        revision, state = _current(db)
        if revision != command["revision"] or action not in NEXT[state]:
            raise Conflict
    elif action not in REPORTS or set(command) != {"id", "action"}:
        raise ValueError("invalid action")
    saved = _write(db, command["id"], action, _stamp(now), False)
    if action in CONTROLS:
        db.execute("UPDATE gps SET last_fix=NULL")
        if action in ("start", "end"):
            db.execute("UPDATE gps SET armed=?,departed=0,segment=0,mode=NULL", (action == "start",))
        start = _stamp(now) if action == "start" else None
        db.execute("UPDATE current SET revision=?,state=?,started=CASE WHEN ? THEN started ELSE ? END WHERE id=1",
                   (command["id"], STATE[action], action in ("pause", "resume"), start))
    return {"saved": int(saved), "duplicates": int(not saved)}


def snapshot(db, now):
    revision, state = _current(db)
    db.execute("INSERT INTO access VALUES (?,1) ON CONFLICT(at) DO UPDATE SET reads=reads+1",
               (_stamp(now.replace(second=0, microsecond=0)),))
    entries = []
    started, = db.execute("SELECT started FROM current WHERE id=1").fetchone()
    trip, history = Journey(), Journey()
    armed, _, _, last, mode = db.execute("SELECT armed,departed,segment,last_fix,mode FROM gps").fetchone()
    fresh = last is not None and _stamp(now - timedelta(seconds=15)) <= last <= _stamp(now)
    spans = list(db.execute("SELECT since,until,segment,mode FROM coverage ORDER BY since"))
    cursor = 0
    marked = set()
    for key, at, action, imported in db.execute("SELECT * FROM journal ORDER BY at,rowid"):
        entry = {"at": at, "action": action, "imported": bool(imported)}
        entries.append(entry)
        if action in ("start", "end"):
            marked.clear()
            trip = Journey()
        if action in REPORTS:
            history.report(key, parse_ts(at).timestamp(), action)
            while cursor < len(spans) and spans[cursor][1] < at:
                cursor += 1
            if cursor < len(spans) and spans[cursor][0] <= at:
                entry["segment"] = spans[cursor][2]
                if action == "mark":
                    marked.add(entry["segment"])
                    entry["separate_marks"] = len(marked) >= 2
            if started and at >= started:
                trip.report(key, parse_ts(at).timestamp(), action)
                trip.reports[key]["segment"] = entry.get("segment")
    decision = trip.review()
    return {"revision": revision, "state": state, "controls": NEXT[state], "entries": entries,
            "gps": {"armed": bool(armed), "mode": mode if fresh else None, "last_fix": last,
                    "coverage": [{"since": a, "until": b, "segment": n, "mode": m} for a, b, n, m in spans[-512:]]},
            "urgency": decision["urgency"], "reasons": decision["reasons"], "rule": decision["rule"],
            "history_reasons": history.review()["reasons"], "as_of": _stamp(now)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    commands = parser.add_subparsers(dest="action", required=True)
    init = commands.add_parser("init")
    init.add_argument("--auth", type=Path)
    init.add_argument("--owner")
    recover = commands.add_parser("rebind")
    recover.add_argument("--auth", type=Path, required=True)
    recover.add_argument("--owner", required=True)
    for action in (*CONTROLS, *REPORTS, "show"):
        commands.add_parser(action)
    export = commands.add_parser("handoff")
    export.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.action in ("init", "rebind"):
        if bool(args.auth) != bool(args.owner):
            parser.error("use --auth and --owner together")
        provision(args.file, args.auth, args.owner, rebind=args.action == "rebind")
        return
    now = datetime.now(timezone.utc)
    with transaction(args.file, now) as db:
        if args.action == "handoff":
            rows = [{"id": k, "at": format_ts(parse_ts(at)), "action": a}
                    for k, at, a in db.execute("SELECT id,at,action FROM journal WHERE imported=0 ORDER BY at,rowid")
                    if a in REPORTS]
            if not rows:
                parser.error("no reports to transfer")
            args.output.mkdir(mode=0o700)
            for offset in range(0, len(rows), BATCH):
                page = args.output / f"reports-{offset // BATCH + 1}.json"
                with os.fdopen(os.open(page, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
                    json.dump({"reports": rows[offset:offset + BATCH]}, out)
            return
        if args.action != "show":
            command = {"id": str(uuid.uuid4()), "action": args.action}
            if args.action in CONTROLS:
                command["revision"] = _current(db)[0]
            apply(db, now, command)
        result = snapshot(db, now)
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, Conflict, OSError, sqlite3.Error):
        raise SystemExit("Journey operation failed. Check permissions, space and journey state.") from None
