#!/usr/bin/env python3
"""Does the SQLite this Python uses have the WAL-reset bug? A stress run on a throwaway database, no network.

One process commits rows, another checkpoints the write-ahead log without pause. SQLite 3.7.0 to 3.51.2 can then lose
committed transactions or corrupt the file (https://sqlite.org/wal.html); fixed in 3.51.3 and in 3.50.7 and 3.44.6.
Exit 1 when that is seen, or when the version is an affected one: this is a race, so not hitting it proves nothing
(docs/RELEASING.md has the measured rates).
Usage: python scripts/sqlite_wal_race.py [seconds]
In the image: podman run --rm --network none --tmpfs /tmp -v ./scripts:/s:ro signalweave:local \\
                python /s/sqlite_wal_race.py 60
The database goes to the temporary directory (TMPDIR). Use a memory-backed one, as above: on a disk the race is
rarely hit. One clean run says little about a build of unknown state: repeat it.
"""
from __future__ import annotations

import multiprocessing
import random
import sqlite3
import sys
import tempfile
import time
from pathlib import Path


def has_fix(version: str) -> bool:
    """By version number only: a distribution may have added the fix to an older one."""
    v = tuple(int(p) for p in version.split("."))
    return v >= (3, 51, 3) or (3, 50, 7) <= v < (3, 51) or (3, 44, 6) <= v < (3, 45)


def checkpoint(path: str, stop) -> None:
    db = sqlite3.connect(path, timeout=10)
    try:
        while not stop.is_set():
            db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    except sqlite3.DatabaseError:
        pass  # the file is damaged: the writer or the final check reports it


def run(seconds: float) -> str | None:
    """None when every committed row is there and the file is sound, else what is wrong."""
    with tempfile.TemporaryDirectory() as d:
        path = str(Path(d) / "race.db")
        db = sqlite3.connect(path, timeout=10, isolation_level=None)
        for pragma in ("journal_mode=WAL", "synchronous=OFF", "wal_autocheckpoint=0"):
            db.execute(f"PRAGMA {pragma}")
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, pad BLOB)")
        stop = multiprocessing.Event()
        other = multiprocessing.Process(target=checkpoint, args=(path, stop), daemon=True)
        other.start()
        rows, end = 0, time.monotonic() + seconds
        try:
            while time.monotonic() < end:
                n = random.choice((1, 1, 2, 12))  # a short log after a long one is what the bug needs
                db.execute("BEGIN IMMEDIATE")
                for _ in range(n):
                    db.execute("INSERT INTO t (pad) VALUES (zeroblob(3000))")
                db.execute("COMMIT")
                rows += n
            stop.set()
            other.join()
            found = db.execute("SELECT count(*) FROM t").fetchone()[0]
            check = db.execute("PRAGMA integrity_check").fetchone()[0]
        except sqlite3.DatabaseError as exc:
            return f"after {rows} committed rows: {exc}"
        finally:
            stop.set()
            other.join()
            db.close()
        if found != rows:
            return f"{rows} rows committed, {found} found"
        return None if check == "ok" else f"{rows} rows committed, damaged file: {check.splitlines()[0]}"


def main() -> int:
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 30.0
    version, wrong = sqlite3.sqlite_version, run(seconds)
    if wrong:
        print(f"FAIL: SQLite {version}: {wrong}")
        return 1
    if not has_fix(version):
        print(f"FAIL: SQLite {version} is an affected version; the race was not hit in {seconds:g} s")
        return 1
    print(f"ok: SQLite {version}: fixed version, and nothing was lost in {seconds:g} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
