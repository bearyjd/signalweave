"""M4 offline drill for synthetic metadata references. No camera, media or live store."""
import argparse
import hashlib
import json
import sqlite3
import sys
import tomllib
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

root = Path(__file__).resolve().parents[1]
paths = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["pythonpath"]
sys.path[:0] = [str(root / p) for p in paths]

from signalweave_events import format_ts, parse_ts  # noqa: E402
from signalweave_sdk import seconds_since  # noqa: E402
from signalweave_sim.journey import START, demo  # noqa: E402

BEFORE, AFTER, TTL = 300, 600, 72 * 3600


def stamp(at):
    return format_ts(START + timedelta(seconds=at))


def store(path):
    db = sqlite3.connect(path)
    db.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS incidents(id TEXT PRIMARY KEY, expires INTEGER, owner TEXT, review_due INTEGER);
        CREATE TABLE IF NOT EXISTS slots(at INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS claims(
            id TEXT REFERENCES incidents ON DELETE CASCADE,
            at INTEGER REFERENCES slots, PRIMARY KEY(id, at)
        );
    """)
    return db


def attach(db, key, when, received, samples):
    """Replay a completed window. Only metadata available at the mark or later qualifies."""
    db.execute("INSERT INTO incidents VALUES (?,?,NULL,NULL)", (key, when + TTL))
    oldest = received - BEFORE
    eligible = sorted(t for t in samples if max(oldest, when - BEFORE) <= t < when + AFTER)
    db.executemany("INSERT OR IGNORE INTO slots VALUES (?)", ((t,) for t in eligible))
    db.executemany("INSERT INTO claims VALUES (?,?)", ((key, t) for t in eligible))
    return eligible


def counts(db):
    return dict(db.execute("SELECT i.id,count(c.at) FROM incidents i LEFT JOIN claims c USING(id) GROUP BY i.id"))


def expire(db, at):
    with db:
        db.execute("DELETE FROM incidents WHERE expires <= ? AND owner IS NULL", (at,))
        db.execute("DELETE FROM slots WHERE NOT EXISTS(SELECT 1 FROM claims WHERE claims.at=slots.at)")
    return [row[0] for row in db.execute("SELECT at FROM slots ORDER BY at")]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def drill(path):
    events = []
    trip = demo(capture=events)["journey"]
    require(all(e["provenance"]["synthetic"] is True for e in events), "unexpected source")
    fixes = {int(seconds_since(parse_ts(e["timestamp"]), START)): e["metadata"]["fix"] for e in events
             if e["event_type"] == "gps.fix"}
    samples = {t for t, fix in fixes.items() if fix != "none"}
    marks = sorted((r["at"], k) for k, r in trip["review"]["observations"].items() if r["kind"] == "mark")
    (first_at, first), (second_at, second) = marks
    audit = []

    def record(at, action, **details):
        audit.append({"utc": stamp(at), "action": action, **details})

    with closing(store(path)) as db:
        with db:
            left = attach(db, first, first_at, first_at, samples)
        # Abort after writing all rows, before commit. Closing exercises SQLite rollback on reopen.
        attach(db, second, second_at, second_at, samples)
    with closing(store(path)) as db:
        require(counts(db) == {first: len(left)}, "uncommitted incident survived")
        require(expire(db, second_at + AFTER) == left, "lost first incident")
        record(second_at + AFTER, "reopen_after_uncommitted_write", retained=counts(db))
        db.execute("""CREATE TEMP TRIGGER quota BEFORE INSERT ON claims
                      BEGIN SELECT RAISE(ABORT, 'simulated quota'); END""")
        try:
            with db:
                attach(db, second, second_at, second_at, samples)
        except sqlite3.IntegrityError as exc:
            require(str(exc) == "simulated quota", "unexpected write error")
        else:
            raise RuntimeError("expected quota failure")
        require(counts(db) == {first: len(left)}, "partial incident on quota failure")
        record(second_at + AFTER, "quota_rejected", retained=counts(db))
        db.execute("DROP TRIGGER quota")
        with db:
            right = attach(db, second, second_at, second_at, samples)
        shared = db.execute("SELECT count(*) FROM (SELECT at FROM claims GROUP BY at HAVING count(*)=2)").fetchone()[0]
        require(shared == len(set(left) & set(right)) > 0, "missing shared references")
        record(second_at + AFTER, "retry_committed", shared=shared, retained=counts(db))
        received = trip["transport"][-1][0]
        with db:
            late = attach(db, "late-phone", 300, received, samples)
        require(not late, "late mark substituted newer evidence")
        record(received, "late_window_overwritten")
        with db:
            db.execute("UPDATE incidents SET owner=?,review_due=? WHERE id=?", ("demo-owner", TTL + 900, first))
        record(received, "held", incident=first, owner="demo-owner", review_due=stamp(TTL + 900))
        require(expire(db, second_at + TTL - 1) == sorted(set(left) | set(right)), "premature expiry")
        require(expire(db, second_at + TTL) == left and counts(db) == {first: len(left)}, "hold or expiry failed")
        record(second_at + TTL, "expired_unheld", retained=counts(db))
        with db:
            db.execute("UPDATE incidents SET owner=NULL,review_due=NULL WHERE id=?", (first,))
        require(not expire(db, TTL + 900) and not counts(db), "retained data after release")
        record(TTL + 900, "released_and_expired", retained=counts(db))
    windows = []
    for (at, key), slots, receipt in zip([*marks, (300, "late-phone")], [left, right, late],
                                         [first_at, second_at, received], strict=True):
        overwritten = receipt - BEFORE >= at + AFTER
        state = "overwritten" if overwritten else "missing" if not slots else "partial" if len(slots) < 90 else "ready"
        windows.append({"id": key, "mark": stamp(at), "received": stamp(receipt),
                        "since": stamp(at - BEFORE), "until_exclusive": stamp(at + AFTER),
                        "camera": "missing", "audio": "disabled", "gps_samples": len(slots),
                        "gps": state,
                        "missing_fixes": [stamp(t) for t in sorted(fixes)
                                          if not overwritten and at - BEFORE <= t < at + AFTER and t not in samples]})
    return {"provenance": {"synthetic": True}, "version": "evidence-drill-1", "rule": trip["review"]["rule"],
            "windows_before_expiry": windows, "audit": audit}


def artifacts():
    with TemporaryDirectory() as tmp:
        data = drill(Path(tmp) / "drill.db")
    lines = ["SignalWeave M4 | Synthetic metadata only | UTC (+00:00)", "No audio or camera evidence.", ""]
    for window in data["windows_before_expiry"]:
        lines.append(f"{window['received']}  {window['id']}  marked {window['mark']}  "
                     f"GPS {window['gps']}  ({window['gps_samples']} samples)")
    lines.extend(["", "Recovery and expiry audit"])
    lines.extend(f"{e['utc']}  {e['action']}" for e in data["audit"])
    files = {"evidence.json": (json.dumps(data, indent=2, sort_keys=True) + "\n").encode(),
             "timeline.txt": ("\n".join(lines) + "\n").encode()}
    files["MANIFEST.sha256"] = "".join(f"{hashlib.sha256(body).hexdigest()}  {name}\n"
                                       for name, body in files.items()).encode()
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--out", type=Path, help="new output directory")
    modes.add_argument("--verify", type=Path, help="compare an export with a fresh replay")
    args = parser.parse_args()
    files = artifacts()
    try:
        if args.out:
            args.out.mkdir(mode=0o700)
            for name, body in files.items():
                (args.out / name).write_bytes(body)
            print(args.out / "timeline.txt")
        else:
            if {p.name for p in args.verify.iterdir()} != set(files):
                parser.error("unexpected or missing evidence file")
            for name, body in files.items():
                path = args.verify / name
                if (path.is_symlink() or not path.is_file() or path.stat().st_size != len(body)
                        or path.read_bytes() != body):
                    parser.error("synthetic evidence mismatch")
            print("Synthetic files match a fresh replay. This checks consistency only.")
    except OSError:
        parser.error("use an accessible evidence folder and a new output directory")


if __name__ == "__main__":
    main()
