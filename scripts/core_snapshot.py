"""Offline snapshots of the SQLite core database and of the accounts, and what changed after one was taken.
Stop all writers and readers first. See docs/PI-OPERATIONS.md.

    core_snapshot.py backup SOURCE NEW_FILE [--accounts]    a verified copy, never over an existing file
    core_snapshot.py verify FILE [--accounts]
    core_snapshot.py restore SNAPSHOT NEW_FILE [--accounts] [--pause-alerts]
    core_snapshot.py recover SOURCE NEW_FILE [--accounts]   as backup, for a database with a journal beside it
    core_snapshot.py changes SNAPSHOT AUDIT_SOURCE [--full] deletions, consent and retention changes made since
    core_snapshot.py carry REPLACED RESTORED                add to RESTORED the events that only REPLACED has

AUDIT_SOURCE is the replaced core database (damaged is fine, as far as its audit table can be read) or a saved
/api/audit answer. --full adds each whole record, which names people, sensors and zones: for an admin only.
RESTORED (a core database restored from a snapshot, not in use) is the only existing file any of these changes.
Exit status 1: refused, failed, or something may be missing (INCOMPLETE; `recover` has then still written the file).
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import struct
import sys
import tempfile
import time
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / p) for p in ("apps/api", "apps/core", "packages/analytics", "packages/event-schema",
                                        "packages/plugin-sdk")]
from signalweave_api.auth import ROLES  # noqa: E402
from signalweave_core import CoreService, storage  # noqa: E402
from signalweave_core.service import DEFAULT_RETENTION, ROLLUP_FROM_EVENTS, sort_key  # noqa: E402
from signalweave_events import format_ts, parse_ts  # noqa: E402
from signalweave_events.privacy import EVENT_TYPES  # noqa: E402

TABLES = {"events", "audit", "settings", "node_commands", "node_command_meta", "presence_withdrawals",
          "attention_issues", "attention_ignored", "attention_maintenance", "attention_forgotten", "rollup_weather"}
ADDED_LATER = {"attention_forgotten"}  # a core from before it may lack it; the next version to open the file adds it
ACCOUNT_TABLES = {"users": ["name", "role", "salt", "hash"], "sessions": ["token_hash", "name", "expires"],
                  "failures": ["key", "at"]}
# What a second step is (ADR-0034). An older version has none of these tables, and not the module either. This file is
# also run in its image (server_upkeep.py), so nothing newer is imported: the numbers are those of secondstep.py.
KEY_BYTES, RULES = 20, ("nobody", "admins", "everyone")
STEP_TABLES = {"second_step": ["name", "secret", "since"], "used_codes": ["name", "step"],
               "recovery_codes": ["name", "hash"], "sign_in_rules": ["key", "value"]}
# Which accounts see only some places (ADR-0041). An older version has no such tables
LIMIT_TABLES = {"limited": ["name", "salt"], "places": ["name", "node", "sensor", "place"]}
# Passwords that an admin gave and nobody replaced yet (ADR-0042). An older version has no such table
GIVEN_TABLES = {"given_passwords": ["name", "salt"]}
NOT_COPIED = ("sessions", "failures", "tokens", "token_places", "token_days", "code_tries", "stepped",
              "second_step_started")
SIDECARS = ("-wal", "-shm", "-journal")
SCHEMA_VERSION = getattr(storage, "SCHEMA_VERSION", 1)  # code from before the marker is version 1 (ADR-0026)
STAGING = ".sw-copy-"  # a killed run leaves one of these, with a copy of the data in it, for the next run to delete


class Refused(ValueError):
    """The message is a fixed text, safe to print."""


def offline(path: Path):
    if path.name.endswith(SIDECARS):
        raise Refused("reserved SQLite sidecar name")
    if path.is_symlink():
        raise Refused("linked path")
    if any(os.path.lexists(str(path) + suffix) for suffix in SIDECARS):
        raise Refused("a -wal, -shm or -journal file is beside the database. Do not delete it, it can hold stored "
                      "events: use `recover`, which writes a copy that includes them")


def verify_db(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise Refused("integrity check failed")
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    needed = TABLES
    if "settings" in tables:
        row = db.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()
        if row and not (str(row[0]).isdigit() and int(row[0]) <= SCHEMA_VERSION):
            raise Refused("a newer version of SignalWeave wrote this database")
        if not row:  # code from before the marker wrote it
            needed = TABLES - ADDED_LATER
    if not needed <= tables or not db.execute(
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
    """(accounts, admins, digest of the accounts, their second steps and their places). Sessions and failed attempts are
    not part of it."""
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
    steps, limits, given = second_steps(db), added_later(db, LIMIT_TABLES), added_later(db, GIVEN_TABLES)
    if not {name for name, *_ in limits[1]} <= {name for name, _ in limits[0]} or any(
            not isinstance(salt, bytes) for _, salt in limits[0]):  # else somebody could see more than was given
        raise Refused("the places of an account are not usable")
    said = repr(users) + "".join(repr(rows) for rows in (steps, limits, given) if any(rows))
    return len(users), sum(u[1] == "admin" for u in users), hashlib.sha256(said.encode()).hexdigest()


def added_later(db, tables):
    """The rows of these, in an order of their own; none of one that is not there."""
    there = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    rows = []
    for table, columns in tables.items():
        if table not in there:
            rows.append([])
            continue
        if [row[1] for row in db.execute(f"PRAGMA table_info({table})")] != columns:
            raise Refused("not a complete accounts database")
        rows.append(sorted(db.execute(f"SELECT * FROM {table}").fetchall(), key=repr))
    return rows


def second_steps(db):
    """The rows of STEP_TABLES. Somebody whose key is not usable could not sign in."""
    keys, _, codes, rules = rows = added_later(db, STEP_TABLES)
    if any(not isinstance(key, bytes) or len(key) != KEY_BYTES for _, key, _ in keys) or any(
            not isinstance(code, str) or len(code) != 64 for _, code in codes) or any(
            rule not in RULES for name, rule in rules if name == "second_step"):
        raise Refused("a second step is not usable")
    return rows


def drop_sign_ins(db):
    """A copy must not bring back a session or an API token that was ended since, nor keep the addresses of failed
    sign-ins. Second steps, recovery codes and the rule stay: a copy must not be a way in without them."""
    db.execute("PRAGMA temp_store=MEMORY")  # VACUUM's working copy
    db.execute("PRAGMA secure_delete=ON")
    there = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in NOT_COPIED:
        if table in there:  # an older version has only the first two
            db.execute(f"DELETE FROM {table}")
    db.commit()
    db.execute("VACUUM")  # and nothing deleted before the copy lingers in its free pages


def drop_tallies(db):
    """The single taps of a count check may not be kept for a day (ADR-0030), and a copy may be. Its result stays."""
    db.execute("PRAGMA secure_delete=ON")
    row = db.execute("SELECT value FROM settings WHERE key='countchecks'").fetchone()
    try:
        checks = json.loads(row[0]) if row else []
        kept = [c for c in checks if isinstance(c, dict) and "taps" not in c]
    except (ValueError, TypeError):  # core cannot read it either
        checks, kept = None, []
    if kept != checks:
        db.execute("UPDATE settings SET value=? WHERE key='countchecks'", (json.dumps(kept, sort_keys=True),))
        db.commit()


@contextmanager
def staging(directory: Path):
    """A private working directory. The lock is let go of when this run ends, however it ends."""
    with tempfile.TemporaryDirectory(dir=directory, prefix=STAGING) as tmp:  # mode 0700
        fd = os.open(tmp, os.O_RDONLY)
        try:
            with suppress(OSError):  # a file system without locks: a leftover is then named and not removed
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield Path(tmp)
        finally:
            os.close(fd)


def abandoned(left: Path) -> bool:
    """Whether the run that made this working copy is over."""
    if left.is_symlink() or time.time() - left.stat().st_mtime < 5:  # it may be about to take its lock
        return False
    fd = os.open(left, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    finally:
        os.close(fd)


def leftovers(*directories: Path) -> list[Path]:
    """Deletes the working copies that a killed run left behind: they hold all of the data, also what may not be kept
    for a day (ADR-0030). Returns those that stay, because another run may be using them or they cannot be deleted."""
    stay = []
    for left in sorted({p for d in directories for p in d.glob(STAGING + "*")}):
        with suppress(OSError):
            if abandoned(left):
                shutil.rmtree(left)
        if os.path.lexists(left):
            stay.append(left)
    return stay


def snapshot(source: Path, target: Path | None = None, *, accounts: bool = False, change=None):
    """Verify `source`, and copy it to `target` if there is one. `change` is applied to the copy before it gets its
    name. Returns what the verification found."""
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
        with staging(target.parent) as tmp:
            staged = tmp / "core.db"
            staged.touch(mode=0o600)
            with closing(sqlite3.connect(staged)) as dest:
                db.backup(dest)
                dest.execute("PRAGMA journal_mode=DELETE")
                if accounts:
                    drop_sign_ins(dest)
                else:
                    drop_tallies(dest)
                if change:
                    change(dest)
                if check(dest) != result:
                    raise Refused("copy mismatch")
            offline(staged)
            offline(source)
            publish(staged, target)
    return result


def pause_alerts(db: sqlite3.Connection) -> bool:
    """Switch the sending of alerts off in a restored database that nothing uses yet. Whether it was on."""
    paused = False
    with db:
        for key in ("alert_delivery", "alert_mail"):
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            held = json.loads(row[0]) if row else {}
            db.execute("DELETE FROM settings WHERE key=?", (key + "_test",))
            if held.get("enabled"):
                held.update(enabled=False, paused=True)
                db.execute("UPDATE settings SET value=? WHERE key=?", (json.dumps(held, sort_keys=True), key))
                paused = True
    return paused


def publish(staged: Path, target: Path):
    with staged.open("rb") as f:
        os.fsync(f.fileno())
    offline(target)
    os.link(staged, target)  # never replaces an existing file, even if another copy won the race
    fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# -- a database with its journal beside it --------------------------------------------------------------
def _wal_sum(data: bytes, order: str, a: int, b: int) -> tuple[int, int]:
    words = struct.unpack(f"{order}{len(data) // 4}I", data)
    for x, y in zip(words[::2], words[1::2], strict=True):
        a = (a + x + b) & 0xFFFFFFFF
        b = (b + y + a) & 0xFFFFFFFF
    return a, b


def _wal_index(path: Path | None, salts: bytes) -> int | None:
    """How many frames of the journal with these salts were committed, by the header of its index (-shm). SQLite
    writes it after the last frame of a transaction and before it reports the commit, so in the first transaction of
    a new journal it says 0, with other salts. None if it does not say."""
    try:
        with path.open("rb") as f:
            head, again = f.read(48), f.read(48)
    except (OSError, AttributeError):
        return None
    if len(head) < 48 or head != again or struct.unpack_from("=I", head)[0] != 3007000 or \
            _wal_sum(head[:40], "=", 0, 0) != struct.unpack("=2I", head[40:]):
        return None
    frames = struct.unpack_from("=I", head, 16)[0]
    return frames if head[32:40] == salts or not frames else None


RESETS = 1 << 20  # more often than any journal here is started over in its life


def _is_older(salts: tuple[int, int], frame: tuple[int, int]) -> bool:
    """Whether the salts of a frame are those of an earlier journal in the same file. SQLite adds 1 to the first one
    each time it starts the journal over, and makes up the second one. Zeros and ones are what damage looks like."""
    return 1 <= (salts[0] - frame[0]) & 0xFFFFFFFF <= RESETS and frame[1] not in (salts[1], 0, 0xFFFFFFFF)


def read_wal(path: Path, index: Path | None = None) -> tuple[int, int | None, bool]:
    """(transactions SQLite will bring in, finished ones it will leave out or None if it cannot tell, whether an
    unfinished one is at the end). SQLite drops everything from the first bad checksum on and says nothing
    (https://www.sqlite.org/fileformat2.html#the_write_ahead_log). Frames after the last commit belong either to a
    transaction that was never committed (a full disk, a kill, a change of mind), and then nobody was told that it is
    stored, or to one whose end was cut off later. Only `index`, the -shm file, can tell the two apart.

    Behind them can be frames from before the journal was last started over. Once one is found, all that follows is as
    old. A frame with neither these salts nor older ones is damaged, and counts as one of this journal."""
    with path.open("rb") as f:
        head = f.read(32)
        if not head:
            return 0, 0, False
        if len(head) < 32:
            return 0, None, False
        magic, _, size, _, salt1, salt2, *stated = struct.unpack(">8I", head)
        order = ">" if magic & 1 else "<"
        total = _wal_sum(head[:24], order, 0, 0)
        if magic & ~1 != 0x377F0682 or total != tuple(stated) or not 512 <= size <= 65536 or size & (size - 1):
            return 0, None, False
        good, kept, lost, unfinished, number, last = True, 0, 0, False, 0, 0
        mine, before = True, total  # whether the frame before this one is of this journal, and its checksum
        while frame := f.read(24 + size):
            number += 1
            if len(frame) < 24 + size:
                old = len(frame) >= 16 and _is_older((salt1, salt2), struct.unpack_from(">2I", frame, 8))
                unfinished = unfinished or mine and not old
                break
            page, commit, s1, s2, *stated = struct.unpack(">6I", frame[:24])
            follows = mine and _wal_sum(frame[:8] + frame[24:], order, *before) == tuple(stated)
            before = tuple(stated)
            good = good and follows and page > 0 and (s1, s2) == (salt1, salt2)
            if good:
                kept, unfinished = kept + (commit > 0), commit == 0
                last = number if commit else last
            elif follows or (s1, s2) == (salt1, salt2):
                lost, unfinished = lost + (commit > 0), unfinished or commit == 0
            elif mine and not _is_older((salt1, salt2), (s1, s2)):
                unfinished = True  # damaged: not even its commit field can be trusted
            else:
                mine = False
    stored = _wal_index(index, head[16:24])
    if not lost and (unfinished and stored != last or stored is not None and stored > last):
        lost = None
    return kept, lost, unfinished


def work_copy(path: Path, tmp: Path) -> tuple[Path, list[str], list[str]]:
    """A private copy of a database and its journal, for SQLite to bring the journal in: (copy, doubts, notes)."""
    copy, doubts, notes = tmp / "core.db", [], []
    present = [s for s in SIDECARS if os.path.lexists(str(path) + s)]
    if path.is_symlink() or any(os.path.islink(str(path) + s) for s in present):
        raise Refused("linked path")
    for suffix in ["", *(s for s in present if s != "-shm")]:
        part = Path(str(copy) + suffix)
        part.touch(mode=0o600)
        shutil.copyfile(str(path) + suffix, part)
    if "-wal" in present:
        _, lost, unfinished = read_wal(Path(str(copy) + "-wal"), Path(str(path) + "-shm"))
        if lost is None:
            doubts.append("the journal (-wal) or its end cannot be read: what was stored last may be missing" + (
                "" if "-shm" in present else ". Copy the -shm file along if there is one: it can settle this"))
        elif lost:
            doubts.append(f"the journal (-wal) is damaged: {lost} transactions that were stored in it are missing")
        elif unfinished:
            notes.append("the journal ends in a transaction that was not finished. That is normal after a full disk or "
                         "a killed core; otherwise the end of the journal is missing")
    elif "-shm" in present:
        doubts.append("there is a -shm file but no journal (-wal): what was stored last may be missing")
    if "-journal" in present:
        with open(str(copy) + "-journal", "rb") as f:
            head = f.read(12)  # SQLite writes 8 fixed bytes and a count when it syncs, and only then the database
            if any(head) and head[:8] != b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7":  # all 0: never synced, or done with
                doubts.append("the rollback journal (-journal) cannot be read: the last change may be half done")
    return copy, doubts, notes


def recover(source: Path, target: Path, *, accounts: bool = False):
    """A verified single file made of `source` and the journal beside it, neither of which is touched. The way out
    after a kill, and after a full disk, where even a clean stop leaves the journal. (result, doubts, notes)"""
    check = verify_accounts if accounts else verify_db
    if not source.is_file() or not source.stat().st_size:
        raise Refused("missing or empty source")
    offline(target)
    if target.exists():
        raise FileExistsError(target)
    with staging(target.parent) as tmp:
        staged, doubts, notes = work_copy(source, tmp)
        with closing(sqlite3.connect(staged)) as db:
            db.execute("PRAGMA journal_mode=DELETE")  # brings the journal in
            if accounts:
                drop_sign_ins(db)
            result = check(db)
            if not accounts:
                drop_tallies(db)
        offline(staged)
        publish(staged, target)
    if not any(os.path.lexists(str(source) + s) for s in SIDECARS):
        notes.append("there is no journal beside the source. That is normal after a clean stop; a journal that was "
                     "lost leaves no trace")
    return result, doubts, notes


# -- what a restored snapshot does not know ------------------------------------------------------------
@contextmanager
def readable(path: Path, workdir: Path):
    """(the database as its last writer left it, doubts, notes), without touching it. With a journal beside it (core
    was killed), a private copy is opened, so that SQLite can bring the journal in."""
    if path.is_symlink():
        raise Refused("linked path")
    if not any(os.path.lexists(str(path) + suffix) for suffix in SIDECARS):
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            yield db, [], []
        return
    with staging(workdir) as tmp:
        copy, doubts, notes = work_copy(path, tmp)
        with closing(sqlite3.connect(copy)) as db:
            yield db, doubts, notes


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
        what = (f"type {prefix}" if prefix in EVENT_TYPES
                else "types with one prefix (the audit log does not keep which)" if prefix else "all types")
        kept = ", simulated events only" if d.get("simulated_only") is True else ""
        return f"deletion: {_span(d)}, {what}{kept}, {_count(d.get('removed'))} events"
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


def _sequence(db) -> int:
    """The highest number an audit record ever had: SQLite keeps it apart from the table (AUTOINCREMENT)."""
    row = db.execute("SELECT seq FROM sqlite_sequence WHERE name='audit'").fetchone()
    return row[0] if row else 0


def changes(taken: Path, source: Path, *, full: bool = False) -> tuple[list[str], list[str], list[str]]:
    """What `source` records after the snapshot `taken`: (lines to print, reasons why that may be incomplete, notes).
    `full` adds the records themselves, with the names in them."""
    _, tail = snapshot(taken)
    with closing(sqlite3.connect(taken.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        last = db.execute("SELECT at, kind, detail FROM audit ORDER BY id DESC LIMIT 1").fetchone()
        known = set(db.execute("SELECT node_id, ref, ts FROM presence_withdrawals"))
        numbered = _sequence(db)
    doubts: list[str] = []
    notes: list[str] = []
    notices: list[tuple] = []
    with source.open("rb") as f:
        is_db = f.read(16) == b"SQLite format 3\0"
    if is_db:
        with readable(source, taken.parent) as (db, doubts, notes):
            rows, whole = _audit_rows(db)
            if not whole:
                doubts.append("part of the audit table cannot be read")
            try:
                row = db.execute("SELECT value FROM settings WHERE key='audit_anchor'").fetchone()
                anchor = row[0] if row else ""
                notices = [n for n in db.execute("SELECT node_id, ref, ts FROM presence_withdrawals ORDER BY ts")
                           if n not in known]
                if not all(_is_time(n[2]) for n in notices):
                    doubts.append("a consent withdrawal notice cannot be read")
                    notices = [n for n in notices if _is_time(n[2])]
                if _sequence(db) != (rows[-1][0] if rows else numbered):
                    doubts.append("the end of the audit table is missing")
            except sqlite3.DatabaseError:
                anchor = None
                doubts.append("the withdrawal notices cannot be read")
        at = next((n for n, row in enumerate(rows) if row[4] == tail), None)
        proven = bool(tail)
        if at is None and anchor == tail:
            at = -1  # nothing older is left, and nothing newer is missing
    else:
        rows, intact = _exported(source)
        if not intact:
            doubts.append("core did not find its audit chain intact")
        at = next((n for n, row in enumerate(rows) if last and (row[1], row[2], json.loads(row[3])) ==
                   (last[0], last[1], json.loads(last[2]))), None if last else -1)
        proven = bool(last)
    newest = rows[-1][1] if rows else None
    if not proven:
        doubts.append("the snapshot holds no audit record, so nothing shows that the audit source is from the same "
                      "install or reaches back to the snapshot")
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
            lines.append(when + (f" record {number}" if number is not None else "") + f" {text}"
                         + (f"\n    {json.dumps(d, sort_keys=True)}" if full else ""))
    if sweeps:
        lines.append(f"{sweeps} retention sweeps removed {swept} events (a restored core with the same retention "
                     "days removes them again by itself)")
    if notices:
        lines.append(f"{len(notices)} consent withdrawal notices are not in the snapshot; the newest covers events "
                     f"up to {notices[-1][2]}")
        if full:
            lines += ["    " + json.dumps(dict(zip(("node", "enrollment_ref", "up_to"), n, strict=True)), default=repr)
                      for n in notices]
    if not is_db:
        notes.append("a saved audit answer does not show a withdrawal that had nothing to erase")
    reach = _when(newest, "no record at all") if newest is None or _is_time(newest) else "an unreadable time"
    notes.append(f"the audit source reaches up to {reach}. A journal (-wal) that is gone, or an end that was cut off, "
                 "can leave no trace: compare that time with when core last ran")
    return lines, list(dict.fromkeys(doubts)), notes


# What SQLite says when the file it reads is at fault: damaged, or without the table that is asked for. Any other error
# (a full disk, no memory, no access) says nothing about the data, so it must not pass for "this part is unreadable".
DAMAGE = {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_ERROR, sqlite3.SQLITE_IOERR_READ,
          sqlite3.SQLITE_IOERR_SHORT_READ, sqlite3.SQLITE_IOERR_CORRUPTFS}


def is_damage(exc: sqlite3.DatabaseError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)  # none: Python itself could not convert a value
    return code is None or code in DAMAGE or code & 0xFF in DAMAGE


def _stored_events(db, doubts: list[str]):
    """(node, event id, received, body) of every event that can be read, oldest first."""
    try:
        yield from db.execute("SELECT node_id, event_id, received_at, body FROM events ORDER BY rowid")
    except sqlite3.DatabaseError as exc:
        if not is_damage(exc):
            raise
        doubts.append("part of the events of the replaced database cannot be read")


def _longer_retention(db, core) -> dict[str, int]:
    """The categories that the database `db` keeps for more days than `core` does. ValueError if it cannot be read."""
    try:
        row = db.execute("SELECT value FROM settings WHERE key='retention_days'").fetchone()
        theirs = {k: n for k, n in json.loads(row[0]).items() if k in DEFAULT_RETENTION} if row else {}
    except (sqlite3.DatabaseError, TypeError, AttributeError) as exc:
        if isinstance(exc, sqlite3.DatabaseError) and not is_damage(exc):
            raise
        raise ValueError from exc
    if any(type(n) is not int or not 1 <= n <= 3650 for n in theirs.values()):
        raise ValueError
    mine = core.retention.days
    return {k: n for k, n in theirs.items() if n > mine[k]}


def _losses_since(db, core) -> datetime | None:
    """If the database `db` recorded a deletion or a refusal (those that coverage.py goes by) that `core`, the older
    copy, does not know of: when its last record was made. What cannot be read counts as one."""
    known = {digest for (digest,) in core.db.execute("SELECT hash FROM audit")}
    rows, whole = _audit_rows(db)
    new = [row for row in rows if row[4] not in known]
    if whole and not any(row[2] in ("data.deleted", "privacy.forgotten", "consent.expired")
                         or str(row[2]).startswith("reject.") and '"day": ' in str(row[3]) for row in new):
        return None
    return max((parse_ts(at) for _, at, *_ in new if _is_time(at)), default=datetime.now(timezone.utc))


def carry(source: Path, target: Path) -> tuple[dict[str, int], dict[str, int], list[str], tuple]:
    """Add to `target`, a restored snapshot that nothing uses, the events that `source`, the database it stands in
    for, has and it lacks. The nodes no longer have them. Each goes through core's own ingest with the time it was
    first received, as if its node had sent it again: a consent withdrawal among them erases again, and what the
    privacy rules refuse stays out. `source` may be of a newer schema: only four columns, one setting and the audit log
    are read.

    Deletions and refusals recorded since the snapshot are not taken over, because an admin has to repeat the deletions.
    If there are any, the record of this run says from when to when, and the counts of that time are not known
    (ADR-0029): they lack events, and nothing else would tell.

    The setting is how long data is kept. Core sweeps as soon as it starts, so with an older, shorter setting it would
    delete events that were just added before anyone could change it. The longer of the two is kept for each category;
    a setting that was shortened since is left for a person to repeat, like every other change.

    What cannot be read from `source` is a doubt. A fault while `target` is written is raised: `target` then has only
    part of the events and must not be used.
    (counts, the retention days taken over, doubts, what the verification of the result found)"""
    snapshot(target)
    counts = {"accepted": 0, "duplicate": 0, "rejected": 0, "deferred": 0}
    longer: dict[str, int] = {}
    with readable(source, target.parent) as (db, doubts, _):
        core = CoreService(str(target), node_rate=0)
        try:
            core.throwaway_data()  # flushed once, below
            try:
                longer = _longer_retention(db, core)
            except ValueError:
                doubts.append("how long the replaced database kept data cannot be read, so the snapshot's setting "
                              "applies: if it was made longer since, core deletes the older events when it starts")
            began = max((parse_ts(at) for (at,) in core.db.execute(
                "SELECT MAX(at) FROM audit UNION ALL SELECT MAX(received_at) FROM events") if at), default=None)
            lost = _losses_since(db, core)
            if longer:
                core.set_retention(longer, datetime.now(timezone.utc), "core_snapshot.py")
            for node, event, received, body in _stored_events(db, doubts):
                if lost:
                    lost = max(lost, parse_ts(received))
                if not core.db.execute("SELECT 1 FROM events WHERE node_id=? AND event_id=?",
                                       (node, event)).fetchone():
                    counts[core.ingest(body, parse_ts(received))] += 1
            left_out = counts["rejected"] + counts["deferred"]
            if left_out:
                doubts.append(f"core refused {left_out} of the events")
            unknown = {"since": format_ts(began or datetime(1970, 1, 1, tzinfo=timezone.utc)),
                       "until": format_ts(lost)} if lost else {}
            core.audit(datetime.now(timezone.utc), "restore.carried", {"events": counts["accepted"],
                                                                       "refused": left_out, **unknown})
        finally:
            core.close()
    with target.open("rb") as f:
        os.fsync(f.fileno())
    return counts, longer, doubts, snapshot(target)


def _is_time(value) -> bool:
    try:
        return bool(parse_ts(value))
    except (ValueError, TypeError, AttributeError):
        return False


def _before(when, limit) -> bool:
    try:
        return sort_key(when) < sort_key(limit)
    except AttributeError:
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["backup", "verify", "restore", "recover", "changes", "carry"])
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path, nargs="?",
                        help="new file; for `changes` the audit source, for `carry` the restored one")
    parser.add_argument("--accounts", action="store_true", help="the file is the accounts database (auth.db)")
    parser.add_argument("--pause-alerts", action="store_true", help="restore, for a server that is a copy: it sends no "
                        "alerts until an admin switches that on again")
    parser.add_argument("--full", action="store_true", help="changes: also print the records, with the names in them")
    args = parser.parse_args()
    if (args.action == "verify") != (args.target is None):
        parser.error("backup, restore and recover need a new file, changes an audit source, verify only the file")
    if args.action == "carry" and args.accounts:
        parser.error("carry is for the core database")
    if args.action == "changes" and args.accounts:
        parser.error("the accounts file has no log of its own: compare the account list by hand, and see the audit log "
                     "of the core database for account.*")
    if args.full and args.action != "changes":
        parser.error("--full is for changes")
    if args.pause_alerts and (args.action != "restore" or args.accounts):
        parser.error("--pause-alerts is for a restore of the core database")
    doubts, notes = [], []
    for path in leftovers(*(p.parent for p in (args.source, args.target) if p)):
        print(f"Left by another run and still there: {path} (holds a copy of the data; remove it once no other copy "
              "is running)", file=sys.stderr)
    try:
        if args.action == "changes":
            lines, doubts, notes = changes(args.source, args.target, full=args.full)
        elif args.action == "carry":
            counts, longer, doubts, result = carry(args.source, args.target)
            print(f"{counts['accepted']} events carried over")
            if longer:
                notes.append("Retention: " + ", ".join(f"{k} {n} days" for k, n in longer.items())
                             + ", as in the replaced database, which kept data for longer than the snapshot")
        elif args.action == "recover":
            result, doubts, notes = recover(args.source, args.target, accounts=args.accounts)
        else:
            paused: list[bool] = []
            result = snapshot(args.source, args.target, accounts=args.accounts,
                              change=(lambda db: paused.append(pause_alerts(db))) if args.pause_alerts else None)
            if any(paused):
                notes.append("alerts are not sent from this copy until an admin switches that on again")
    except Refused as exc:
        parser.exit(1, f"Refused: {exc}.\n")
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        parser.exit(1, f"Snapshot failed ({type(exc).__name__}). Check offline status, integrity and disk space.\n")
    if args.action == "changes":
        print("\n".join(lines or ["No deletion, consent or retention change was found after the snapshot"]))
    elif args.accounts:
        print(f"{result[0]} accounts, {result[1]} admin. Not included: sessions (everyone signs in again) "
              "and API tokens (make new ones)")
    else:
        print(f"{result[0]} events, audit tail {result[1] or 'empty'}")
    for note in notes:
        print(f"Note: {note}")
    for doubt in doubts:
        print(f"INCOMPLETE: {doubt}")
    sys.exit(1 if doubts else 0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # stopped, as by podman: the working copy goes
    main()
