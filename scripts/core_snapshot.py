"""Offline SQLite core snapshots. Stop all writers and readers first. See docs/PI-OPERATIONS.md."""
from __future__ import annotations

import argparse
import hashlib
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from signalweave_core.service import ROLLUP_FROM_EVENTS

TABLES = {"events", "audit", "settings", "node_commands", "node_command_meta", "presence_withdrawals",
          "attention_issues", "attention_ignored", "attention_maintenance", "attention_forgotten", "rollup_weather"}


def offline(path: Path):
    if path.name.endswith(("-wal", "-shm", "-journal")):
        raise ValueError("reserved SQLite sidecar name")
    if path.is_symlink() or any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("linked path or database sidecars present")


def verify_db(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("integrity check failed")
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not TABLES <= tables or not db.execute(
            "SELECT 1 FROM settings WHERE key='rollup_weather' AND value='1'").fetchone():
        raise ValueError("requires a current, fully initialized core")
    triggers = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='events'")}
    if not {"rollup_weather_add", "rollup_weather_remove"} <= triggers:
        raise ValueError("missing weather rollup trigger")
    kept = db.execute("SELECT bucket, observations, raining FROM rollup_weather ORDER BY bucket")
    if kept.fetchall() != db.execute(ROLLUP_FROM_EVENTS).fetchall():
        raise ValueError("weather rollup mismatch")
    row = db.execute("SELECT value FROM settings WHERE key='audit_anchor'").fetchone()
    prev = row[0] if row else ""
    for at, kind, detail, digest in db.execute("SELECT at, kind, detail, hash FROM audit ORDER BY id"):
        if hashlib.sha256("\0".join([prev, at, kind, detail]).encode()).hexdigest() != digest:
            raise ValueError("audit chain mismatch")
        prev = digest
    return db.execute("SELECT count(*) FROM events").fetchone()[0], prev


def snapshot(source: Path, target: Path | None = None):
    offline(source)
    if not source.is_file() or not source.stat().st_size:
        raise ValueError("missing or empty source")
    # Immutable opens never create sidecars. This is valid only during the documented offline window.
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        result = verify_db(db)
        if target is None:
            return result
        offline(target)
        if target.exists():
            raise FileExistsError(target)
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".sw-copy-") as tmp:
            staged = Path(tmp) / "core.db"
            staged.touch(mode=0o600)
            with closing(sqlite3.connect(staged)) as dest:
                db.backup(dest)
                dest.execute("PRAGMA journal_mode=DELETE")
                if verify_db(dest) != result:
                    raise ValueError("copy mismatch")
            offline(staged)
            with staged.open("rb") as f:
                os.fsync(f.fileno())
            offline(source)
            offline(target)
            os.link(staged, target)  # never replaces an existing file, even if another copy won the race
            fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["backup", "verify", "restore"])
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path, nargs="?")
    args = parser.parse_args()
    if (args.action == "verify") != (args.target is None):
        parser.error("backup and restore require a fresh target, verify takes only the source")
    try:
        count, tail = snapshot(args.source, args.target)
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        parser.exit(1, f"Snapshot failed ({type(exc).__name__}). Check offline status, integrity and disk space.\n")
    print(f"{count} events, audit tail {tail or 'empty'}")


if __name__ == "__main__":
    main()
