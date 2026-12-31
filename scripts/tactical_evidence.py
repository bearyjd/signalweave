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


def attach(db, key, when, received, samples, *, now):
    """Replay a completed window. Only metadata available at the mark or later qualifies."""
    if now >= when + TTL:
        return None  # An expired replay is distinct from an accepted mark with no available samples.
    db.execute("INSERT INTO incidents VALUES (?,?,NULL,NULL)", (key, when + TTL))
    oldest = received - BEFORE
    eligible = sorted(t for t in samples if max(oldest, when - BEFORE) <= t < when + AFTER)
    db.executemany("INSERT OR IGNORE INTO slots VALUES (?)", ((t,) for t in eligible))
    db.executemany("INSERT INTO claims VALUES (?,?)", ((key, t) for t in eligible))
    return eligible


def counts(db):
    return dict(db.execute("SELECT i.id,count(c.at) FROM incidents i LEFT JOIN claims c USING(id) GROUP BY i.id"))


def expire(db, at, *, current_holds=None):
    """When recovering, replace the snapshot's hold state within the expiry transaction."""
    with db:
        if current_holds is not None:
            db.execute("UPDATE incidents SET owner=NULL, review_due=NULL")
            for key, (owner, due) in current_holds.items():
                changed = db.execute("UPDATE incidents SET owner=?, review_due=? WHERE id=?", (owner, due, key))
                require(changed.rowcount == 1, "backup missing held incident")
        db.execute("DELETE FROM incidents WHERE expires <= ? AND owner IS NULL", (at,))
        db.execute("DELETE FROM slots WHERE NOT EXISTS(SELECT 1 FROM claims WHERE claims.at=slots.at)")
    return [row[0] for row in db.execute("SELECT at FROM slots ORDER BY at")]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def restore(snapshot, target, at, current_holds):
    """Reconcile a fresh, private copy before returning any metadata to the caller."""
    require(current_holds is not None, "current hold state unavailable")
    with closing(store(":memory:")) as recovered:
        snapshot.backup(recovered)
        slots = expire(recovered, at, current_holds=current_holds)
        require(not recovered.execute("PRAGMA foreign_key_check").fetchall(), "orphaned claims")
        if target is not None:
            target.touch(exist_ok=False)
            with closing(sqlite3.connect(target)) as clean:
                recovered.backup(clean)
        return slots, counts(recovered)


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
            left = attach(db, first, first_at, first_at, samples, now=first_at + AFTER)
        # Abort after writing all rows, before commit. Closing exercises SQLite rollback on reopen.
        attach(db, second, second_at, second_at, samples, now=second_at + AFTER)
    with closing(store(path)) as db, closing(sqlite3.connect(":memory:")) as snapshot:
        require(counts(db) == {first: len(left)}, "uncommitted incident survived")
        require(expire(db, second_at + AFTER) == left, "lost first incident")
        record(second_at + AFTER, "reopen_after_uncommitted_write", retained=counts(db))
        db.execute("""CREATE TEMP TRIGGER quota BEFORE INSERT ON claims
                      BEGIN SELECT RAISE(ABORT, 'simulated quota'); END""")
        try:
            with db:
                attach(db, second, second_at, second_at, samples, now=second_at + AFTER)
        except sqlite3.IntegrityError as exc:
            require(str(exc) == "simulated quota", "unexpected write error")
        else:
            raise RuntimeError("expected quota failure")
        require(counts(db) == {first: len(left)}, "partial incident on quota failure")
        record(second_at + AFTER, "quota_rejected", retained=counts(db))
        db.execute("DROP TRIGGER quota")
        with db:
            right = attach(db, second, second_at, second_at, samples, now=second_at + AFTER)
        shared = db.execute("SELECT count(*) FROM (SELECT at FROM claims GROUP BY at HAVING count(*)=2)").fetchone()[0]
        require(shared == len(set(left) & set(right)) > 0, "missing shared references")
        record(second_at + AFTER, "retry_committed", shared=shared, retained=counts(db))
        received = trip["transport"][-1][0]
        with db:
            late = attach(db, "late-phone", 300, received, samples, now=received)
        require(not late, "late mark substituted newer evidence")
        record(received, "late_window_overwritten")
        with db:
            db.execute("UPDATE incidents SET owner=?,review_due=? WHERE id=?", ("demo-owner", TTL + 900, first))
        record(received, "held", incident=first, owner="demo-owner", review_due=stamp(TTL + 900))
        db.backup(snapshot)
        require(snapshot.execute("SELECT owner FROM incidents WHERE id=?", (first,)).fetchone() == ("demo-owner",)
                and counts(snapshot)[first] == len(left), "backup lacks held incident")

        # The surviving primary models an independent, complete source of current hold decisions.
        def holds():
            return {k: (owner, due) for k, owner, due in
                    db.execute("SELECT id, owner, review_due FROM incidents WHERE owner IS NOT NULL")}

        require(expire(db, second_at + TTL - 1) == sorted(set(left) | set(right)), "premature expiry")
        require(expire(db, second_at + TTL) == left and counts(db) == {first: len(left)}, "hold or expiry failed")
        record(second_at + TTL, "expired_unheld", retained=counts(db))
        review = TTL + 900
        try:
            restore(snapshot, None, review, None)
        except RuntimeError as exc:
            require(str(exc) == "current hold state unavailable", "unexpected restore failure")
        else:
            raise RuntimeError("restore allowed without current hold decisions")
        record(review, "restore_blocked_without_hold_state")
        # A review deadline is not a release. The held samples must survive this restore.
        slots, retained = restore(snapshot, None, review, holds())
        require(slots == left and retained == counts(db), "restore lost held samples or revived unheld ones")
        record(review, "restored_before_release", retained=retained)
        with db:
            db.execute("UPDATE incidents SET owner=NULL,review_due=NULL WHERE id=?", (first,))
        require(not expire(db, TTL + 900) and not counts(db), "retained data after release")
        record(TTL + 900, "released_and_expired", retained=counts(db))
        restored = path.with_name("restored.db")
        require(restore(snapshot, restored, review + 1, holds()) == ([], {}), "stale hold resurrected")
        record(review + 1, "restored_after_release", retained={})
        with closing(store(restored)) as reopened:
            with reopened:
                for when, key, receipt in [(first_at, first, first_at), (second_at, second, second_at),
                                           (300, "late-phone", received)]:
                    require(attach(reopened, key, when, receipt, samples, now=review + 2) is None, "expired replay")
            remaining = {table: reopened.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                         for table in ("incidents", "claims", "slots")}
            require(not any(remaining.values()), "data returned after restart")
            record(review + 2, "expired_replays_rejected", rejected=3, remaining=remaining)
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
