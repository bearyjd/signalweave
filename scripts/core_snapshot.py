"""Offline snapshots of the SQLite core database and of the accounts, and what changed after one was taken.
Stop all writers and readers first. See docs/PI-OPERATIONS.md.

    core_snapshot.py backup SOURCE NEW_FILE [--accounts]    a verified copy, never over an existing file
    core_snapshot.py verify FILE [--accounts]
    core_snapshot.py restore SNAPSHOT NEW_FILE [--accounts]
    core_snapshot.py changes SNAPSHOT AUDIT_SOURCE          deletions, consent and retention changes made since

AUDIT_SOURCE is the replaced core database (damaged is fine, as far as its audit table can be read) or a saved
/api/audit answer. Exit status 1: refused, failed, or (changes) the list may be incomplete.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / p) for p in ("apps/api", "apps/core", "packages/event-schema", "packages/plugin-sdk")]
from signalweave_api.auth import ROLES  # noqa: E402
from signalweave_core.service import DEFAULT_RETENTION, ROLLUP_FROM_EVENTS, sort_key  # noqa: E402
from signalweave_events import format_ts, parse_ts  # noqa: E402
from signalweave_events.privacy import EVENT_TYPES  # noqa: E402

TABLES = {"events", "audit", "settings", "node_commands", "node_command_meta", "presence_withdrawals",
          "attention_issues", "attention_ignored", "attention_maintenance", "attention_forgotten", "rollup_weather"}
ACCOUNT_TABLES = {"users": ["name", "role", "salt", "hash"], "sessions": ["token_hash", "name", "expires"],
                  "failures": ["key", "at"]}
SIDECARS = ("-wal", "-shm", "-journal")
STAGING = ".sw-copy-"  # a killed run leaves one of these, with a copy of the data in it


class Refused(ValueError):
    """The message is a fixed text, safe to print."""


def offline(path: Path):
    if path.name.endswith(SIDECARS):
        raise Refused("reserved SQLite sidecar name")
    if path.is_symlink() or any(os.path.lexists(str(path) + suffix) for suffix in SIDECARS):
        raise Refused("linked path or database sidecars present")


def verify_db(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise Refused("integrity check failed")
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not TABLES <= tables or not db.execute(
            "SELECT 1 FROM settings WHERE key='rollup_weather' AND value='1'").fetchone():
        raise Refused("requires a current, fully initialized core")
    triggers = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='events'")}
    if not {"rollup_weather_add", "rollup_weather_remove"} <= triggers:
        raise Refused("missing weather rollup trigger")
    kept = db.execute("SELECT bucket, observations, raining FROM rollup_weather ORDER BY bucket")
    if kept.fetchall() != db.execute(ROLLUP_FROM_EVENTS).fetchall():
        raise Refused("weather rollup mismatch")
    row = db.execute("SELECT value FROM settings WHERE key='audit_anchor'").fetchone()
    prev = row[0] if row else ""
    for at, kind, detail, digest in db.execute("SELECT at, kind, detail, hash FROM audit ORDER BY id"):
        if hashlib.sha256("\0".join([prev, at, kind, detail]).encode()).hexdigest() != digest:
            raise Refused("audit chain mismatch")
        prev = digest
    return db.execute("SELECT count(*) FROM events").fetchone()[0], prev


def verify_accounts(db):
    """(accounts, admins, digest of the accounts). Sessions and failed attempts are not part of it."""
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise Refused("integrity check failed")
    for table, columns in ACCOUNT_TABLES.items():
        if [row[1] for row in db.execute(f"PRAGMA table_info({table})")] != columns:
            raise Refused("not a complete accounts database")
    users = db.execute("SELECT name, role, salt, hash FROM users ORDER BY name").fetchall()
    if not users:
        raise Refused("no accounts in it")
    for name, role, salt, digest in users:
        if not (isinstance(name, str) and name and role in ROLES and isinstance(salt, bytes) and len(salt) == 16
                and isinstance(digest, bytes) and len(digest) == 32):
            raise Refused("an account record is not usable")
    return len(users), sum(u[1] == "admin" for u in users), hashlib.sha256(repr(users).encode()).hexdigest()


def drop_sign_ins(db):
    """A copy must not bring back a session that was signed out since, nor keep the addresses of failed sign-ins."""
    db.execute("PRAGMA temp_store=MEMORY")  # VACUUM's working copy
    db.execute("PRAGMA secure_delete=ON")
    db.execute("DELETE FROM sessions")
    db.execute("DELETE FROM failures")
    db.commit()
    db.execute("VACUUM")  # and nothing deleted before the copy lingers in its free pages


def leftovers(*directories: Path) -> list[Path]:
    """Working copies that a killed run left behind. Reported, never deleted: another run may be using one."""
    return sorted({p for d in directories for p in d.glob(STAGING + "*")})


def snapshot(source: Path, target: Path | None = None, *, accounts: bool = False):
    """Verify `source`, and copy it to `target` if there is one. Returns what the verification found."""
    check = verify_accounts if accounts else verify_db
    offline(source)
    if not source.is_file() or not source.stat().st_size:
        raise Refused("missing or empty source")
    # Immutable opens never create sidecars. This is valid only during the documented offline window.
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        result = check(db)
        if target is None:
            return result
        offline(target)
        if target.exists():
            raise FileExistsError(target)
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=STAGING) as tmp:
            staged = Path(tmp) / "core.db"
            staged.touch(mode=0o600)
            with closing(sqlite3.connect(staged)) as dest:
                db.backup(dest)
                dest.execute("PRAGMA journal_mode=DELETE")
                if accounts:
                    drop_sign_ins(dest)
                if check(dest) != result:
                    raise Refused("copy mismatch")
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


# -- what a restored snapshot does not know ------------------------------------------------------------
@contextmanager
def readable(path: Path, workdir: Path):
    """The database as its last writer left it, without touching it. With a journal beside it (core was killed),
    a private copy is opened, so that SQLite can bring the journal in."""
    if path.is_symlink():
        raise Refused("linked path")
    present = [suffix for suffix in SIDECARS if os.path.lexists(str(path) + suffix)]
    if not present:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            yield db
        return
    with tempfile.TemporaryDirectory(dir=workdir, prefix=STAGING) as tmp:  # mode 0700
        for suffix in ["", *(s for s in present if s != "-shm")]:
            shutil.copyfile(str(path) + suffix, os.path.join(tmp, "core.db" + suffix))
        with closing(sqlite3.connect(os.path.join(tmp, "core.db"))) as db:
            yield db


def _count(value) -> str:
    return str(value) if type(value) is int and value >= 0 else "an unreadable number of"


def _when(value, empty: str) -> str:
    return empty if value is None else format_ts(parse_ts(value))


def _span(d: dict) -> str:
    return f"{_when(d.get('since'), 'the beginning')} to {_when(d.get('until'), 'the end')}"


def describe(kind: str, d: dict) -> str | None:
    """One audit record in words, or None if it is not a deletion, consent or retention change. No user, node,
    sensor, zone or enrolment name: the record itself, which only an admin can read, has them."""
    if kind == "data.deleted":
        prefix = d.get("prefix")
        what = f"type {prefix}" if prefix in EVENT_TYPES else "types with one prefix" if prefix else "all types"
        return f"deletion: {_span(d)}, {what}, {_count(d.get('removed'))} events"
    if kind == "privacy.forgotten":
        limits = "".join(f", one {k} only" for k in ("sensor", "zone") if d.get(k))
        return f"deletion (forget): {_span(d)}{limits}, {_count(d.get('removed'))} events"
    if kind == "presence.withdrawn":
        return f"consent withdrawal: one enrolled device, {_count(d.get('removed'))} events erased"
    if kind == "consent.cleared":
        return "consent change: the deadline of one sensor was removed"
    if kind in ("consent.granted", "consent.renewed"):
        return f"consent change: one sensor was {kind[8:]} until {_when(d.get('ends'), 'an unreadable time')}"
    if kind in ("consent.expired", "consent.stopped", "consent.restarted"):
        return {"consent.expired": "consent withdrawal: the consent for one sensor ended",
                "consent.stopped": "consent withdrawal: one sensor confirmed that it stopped",
                "consent.restarted": "consent change: one sensor ran again after its consent had ended"}[kind]
    if kind == "retention.changed":
        days = d.get("days") if isinstance(d.get("days"), dict) else {}
        return "retention change: " + ", ".join(f"{k} {_count(days.get(k))} days" for k in DEFAULT_RETENTION)
    return None  # retention.level repeats retention.changed


def _audit_rows(db) -> tuple[list[tuple], bool]:
    """(id, at, kind, detail, hash), oldest first, and whether all could be read: around a damaged page, what can be
    reached from either end."""
    found, whole = {}, True
    for order in ("ASC", "DESC"):
        try:
            for row in db.execute(f"SELECT id, at, kind, detail, hash FROM audit ORDER BY id {order}"):
                found[row[0]] = row
            break
        except sqlite3.DatabaseError:
            whole = False
    return [found[k] for k in sorted(found)], whole


def _exported(path: Path) -> tuple[list[tuple], bool]:
    """A saved answer of /api/audit (newest first)."""
    try:
        doc = json.loads(path.read_text())
        rows = [(None, at, kind, json.dumps(d, sort_keys=True), None) for at, kind, d in doc["records"][::-1]]
        return rows, doc["chain_intact"] is True
    except (ValueError, KeyError, TypeError):
        raise Refused("the audit source is neither a core database nor a saved /api/audit answer") from None


def changes(taken: Path, source: Path) -> tuple[list[str], list[str]]:
    """What `source` records after the snapshot `taken`: (lines to print, reasons why that may be incomplete)."""
    _, tail = snapshot(taken)
    with closing(sqlite3.connect(taken.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        last = db.execute("SELECT at, kind, detail FROM audit ORDER BY id DESC LIMIT 1").fetchone()
        known = set(db.execute("SELECT node_id, ref, ts FROM presence_withdrawals"))
    doubts: list[str] = []
    notices: list[str] = []
    with source.open("rb") as f:
        is_db = f.read(16) == b"SQLite format 3\0"
    if is_db:
        with readable(source, taken.parent) as db:
            rows, whole = _audit_rows(db)
            if not whole:
                doubts.append("part of the audit table cannot be read")
            try:
                row = db.execute("SELECT value FROM settings WHERE key='audit_anchor'").fetchone()
                anchor = row[0] if row else ""
                notices = [ts for *ref, ts in db.execute("SELECT node_id, ref, ts FROM presence_withdrawals")
                           if (*ref, ts) not in known]
            except sqlite3.DatabaseError:
                anchor = None
                doubts.append("the withdrawal notices cannot be read")
        at = next((n for n, row in enumerate(rows) if row[4] == tail), None)
        if at is None and anchor == tail:
            at = -1  # nothing older is left, and nothing newer is missing
    else:
        rows, intact = _exported(source)
        if not intact:
            doubts.append("core did not find its audit chain intact")
        at = next((n for n, row in enumerate(rows) if last and (row[1], row[2], json.loads(row[3])) ==
                   (last[0], last[1], json.loads(last[2]))), None if last else -1)
    if at is not None:
        rows, prev = rows[at + 1:], tail
        for _, when, kind, detail, digest in rows if is_db else ():
            if hashlib.sha256("\0".join([prev, str(when), str(kind), str(detail)]).encode()).hexdigest() != digest:
                doubts.append("the audit chain is broken after the snapshot: a record was changed or is missing")
                break
            prev = digest
    else:
        doubts.append("the snapshot's last audit record is not in the audit source (pruned, cut off, or from another "
                      "install): records are listed by time instead")
        rows = [r for r in rows if last is None or not _before(r[1], last[0])]
    lines, sweeps, swept = [], 0, 0
    for number, when, kind, detail, _ in rows:
        try:
            d = json.loads(detail)
            if kind == "retention.sweep":
                sweeps, swept = sweeps + 1, swept + int(d["removed"])
                continue
            text = describe(kind, d)
            when = format_ts(parse_ts(when))
        except (ValueError, KeyError, TypeError, AttributeError):
            doubts.append("a record cannot be read")
            continue
        if text:
            lines.append(when + (f" record {number}" if number is not None else "") + f" {text}")
    if sweeps:
        lines.append(f"{sweeps} retention sweeps removed {swept} events (a restored core with the same retention "
                     "days removes them again by itself)")
    if notices:
        lines.append(f"{len(notices)} consent withdrawal notices are not in the snapshot; the newest covers events "
                     f"up to {max(notices)}")
    elif not is_db:
        lines.append("Note: a saved audit answer does not show a withdrawal that had nothing to erase")
    return lines, list(dict.fromkeys(doubts))


def _before(when, limit) -> bool:
    try:
        return sort_key(when) < sort_key(limit)
    except AttributeError:
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["backup", "verify", "restore", "changes"])
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path, nargs="?", help="new file, or for `changes` the audit source")
    parser.add_argument("--accounts", action="store_true", help="the file is the accounts database (auth.db)")
    args = parser.parse_args()
    if (args.action == "verify") != (args.target is None):
        parser.error("backup and restore require a fresh target, changes an audit source, verify only the file")
    if args.action == "changes" and args.accounts:
        parser.error("account changes are not audited: compare the account list by hand")
    for path in leftovers(*(p.parent for p in (args.source, args.target) if p)):
        print(f"Left by an interrupted run, not deleted: {path} (holds a copy of the data; remove it once no other "
              "copy is running)", file=sys.stderr)
    try:
        if args.action == "changes":
            lines, doubts = changes(args.source, args.target)
        else:
            result = snapshot(args.source, args.target, accounts=args.accounts)
    except Refused as exc:
        parser.exit(1, f"Refused: {exc}.\n")
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        parser.exit(1, f"Snapshot failed ({type(exc).__name__}). Check offline status, integrity and disk space.\n")
    if args.action == "changes":
        print("\n".join(lines or ["No deletion, consent or retention change is recorded after the snapshot"]))
        for doubt in doubts:
            print(f"INCOMPLETE: {doubt}")
        sys.exit(1 if doubts else 0)
    if args.accounts:
        print(f"{result[0]} accounts, {result[1]} admin. Not included: sessions (everyone signs in again)")
    else:
        print(f"{result[0]} events, audit tail {result[1] or 'empty'}")


if __name__ == "__main__":
    main()
