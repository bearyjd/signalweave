"""Time a large partial delete in two versions of core, and what each index and the trigger add to it (SQLite).

    python scripts/bench_delete.py [--base REV] [--days 90] [--delete-days 7] [--repeats 5] [--db PATH] [--costs]

Builds a seeded synthetic database: two simulated days, repeated with new times and event ids (--db keeps the file
and reuses it). Every sample is a fresh process on a fresh copy of that file. The two versions, this tree and the
core of --base taken from git, take turns, and the order is swapped every round. While one process deletes, another
one ingests with the same version, as core does while the API deletes; "ingest waited" is its slowest event.

Before the timing, both versions run a list of deletes and sweeps on a small database: events, rollup, audit records,
counts and query results must be equal, or the script exits 1. --costs times the --base version with one index, or
the trigger, removed at a time. CPU time is printed because it moves less than wall time on a busy machine.
Needs a git checkout and the simulator's packages; writes only to a temporary directory and to --db.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median, quantiles

ROOT = Path(__file__).resolve().parents[1]
BASE = "78a4267"  # the last commit on which the trigger did the work of a delete
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
TILE_DAYS, MAX_DAYS = 2, 90
WRITER = "bench-writer"
MEASURES = (("delete_s", "delete, whole call, s"), ("cpu_s", "delete, CPU, s"), ("scrub_s", "of it WAL truncate, s"),
            ("wait_s", "ingest waited, s"), ("wal_mb", "WAL at its largest, MB"),
            ("left_mb", "WAL left after it, MB"), ("grown_mb", "file growth, MB"))


def tree_path(tree: Path) -> str:
    """PYTHONPATH that makes a child import signalweave from `tree` and nowhere else."""
    parts = [p for group in ("packages", "apps", "adapters") for p in sorted((tree / group).glob("*")) if p.is_dir()]
    return os.pathsep.join(str(p) for p in [*parts, tree / "simulations"])


# -- run in a child process, with the version of core that PYTHONPATH selects -----------------------------------
def build(path: str, days: int, seed: int) -> None:
    from signalweave_core import CoreService
    from signalweave_core.service import sort_key
    from signalweave_events import format_ts, parse_ts
    from signalweave_sim.scenario import Scenario, run_scenario

    tile = run_scenario(Scenario(seed=seed, days=TILE_DAYS, start=START)).core.db.execute(
        "SELECT * FROM events ORDER BY rowid").fetchall()
    core, rng = CoreService(path), random.Random(seed)
    core.throwaway_data()
    core.db.execute("PRAGMA cache_size=-1000000")

    def rows():
        for first in range(0, days, TILE_DAYS):
            shift = timedelta(days=first)
            for row in tile:
                at = parse_ts(row[1]) + shift
                if at >= START + timedelta(days=days):
                    continue
                ts, event_id = format_ts(at), f"{rng.getrandbits(128):032x}"
                body = {**json.loads(row[11]), "event_id": event_id, "timestamp": ts}
                yield (event_id, sort_key(ts), *row[2:10], format_ts(parse_ts(row[10]) + shift), json.dumps(body))

    with core.db:
        core.db.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows())
    core._truncate_wal()
    assert core.verify_rollups()
    (count,) = core.db.execute("SELECT COUNT(*) FROM events").fetchone()
    print(json.dumps({"events": count, "bytes": core.storage.size_bytes()}))
    core.close()


def digest(core, now: datetime) -> str:
    """Everything a delete may change, except what the competing writer added."""
    from signalweave_events import format_ts
    out = hashlib.sha256()
    for sql in (f"SELECT rowid, * FROM events WHERE sensor_id!='{WRITER}' ORDER BY rowid",
                f"SELECT * FROM rollup_weather WHERE bucket<'{format_ts(now)[:19]}' ORDER BY bucket",
                "SELECT * FROM audit ORDER BY id", "SELECT * FROM presence_withdrawals ORDER BY node_id, ref",
                "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"):
        for row in core.db.execute(sql):
            out.update(repr(tuple(row)).encode())
    return out.hexdigest()


def write_until_told(path: str, now: datetime) -> None:
    """Ingest until stdin closes, one event about every 5 ms, offering an event again if the database is locked."""
    from signalweave_core import CoreService
    from signalweave_events import format_ts, make_event
    core, waits, retries, n = CoreService(path, backfill=False), [], 0, 0
    os.set_blocking(sys.stdin.fileno(), False)
    while True:
        at = now + timedelta(seconds=n)
        event = json.dumps(make_event(
            sensor_id=WRITER, node_id=WRITER, event_type="weather.observation", when=at, adapter="bench",
            synthetic=True, event_id=f"{n:032x}", metadata={"temp_c": 1.0, "raining": n % 2 == 0}).to_dict())
        began = time.perf_counter()
        while True:
            try:
                state = core.ingest(event, at)
                break
            except core.storage.transient_errors:
                core.db.rollback()
                retries += 1
        waits.append(time.perf_counter() - began)
        assert state == "accepted", (state, format_ts(at))
        n += 1
        if n == 3:
            print("ready", flush=True)
        try:
            if os.read(sys.stdin.fileno(), 1) == b"":
                break
        except BlockingIOError:
            pass
        time.sleep(0.005)
    print(json.dumps({"accepted": n, "retries": retries, "wait_s": max(waits[3:], default=0.0)}))
    core.close()


def delete_once(path: str, spec: dict) -> None:
    from signalweave_core import CoreService
    from signalweave_events import format_ts
    core, now = CoreService(path), START + timedelta(days=spec["days"])
    if spec.get("without"):
        kind = "TRIGGER" if spec["without"].startswith("rollup") else "INDEX"
        core.db.execute(f"DROP {kind} {spec['without']}")
        core.db.commit()
        core._truncate_wal()
    size, seen = core.storage.size_bytes(), {}
    step = "_truncate_wal_after_delete" if hasattr(core, "_truncate_wal_after_delete") else "_truncate_wal"
    scrub = getattr(core, step)

    def timed_scrub():
        seen["wal_mb"] = os.path.getsize(path + "-wal") / 1e6
        began = time.perf_counter()
        scrub()
        seen["scrub_s"] = time.perf_counter() - began
        # a writer may have added a few pages by now; a refused truncation leaves everything
        seen["left_mb"] = os.path.getsize(path + "-wal") / 1e6

    setattr(core, step, timed_scrub)
    writer = None
    if spec.get("writer"):
        writer = subprocess.Popen([sys.executable, __file__, "--child", "write", path, json.dumps(spec)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        assert writer.stdout.readline() == "ready\n"
    wall, cpu = time.perf_counter(), time.process_time()
    removed = core.delete_events(now, "bench", since=format_ts(now - timedelta(days=spec["delete_days"])),
                                 until=format_ts(now), prefix=spec.get("prefix", ""))
    seen["delete_s"], seen["cpu_s"] = time.perf_counter() - wall, time.process_time() - cpu
    if writer:
        report = json.loads(writer.communicate(timeout=120)[0])
        assert writer.returncode == 0
        kept = core.db.execute("SELECT COUNT(*) FROM events WHERE sensor_id=?", (WRITER,)).fetchone()[0]
        seen.update(wait_s=report["wait_s"], retries=report["retries"], lost=report["accepted"] - kept)
    seen.update(removed=removed, grown_mb=(core.storage.size_bytes() - size) / 1e6)
    if not spec.get("without"):
        assert core.verify_rollups() and core.verify_audit()
        seen["digest"] = digest(core, now)
    core.close()
    print(json.dumps(seen))


def cases(path: str, days: int) -> None:
    """The deletes that both versions must agree on, one after the other on one file, so that errors add up."""
    from signalweave_core import CoreService
    from signalweave_events import format_ts
    core, end, out = CoreService(path), START + timedelta(days=days), {}
    hour = timedelta(hours=1)

    def note(name, removed):
        assert core.verify_rollups() and core.verify_audit()
        now = end + timedelta(days=800)
        stats = core.storage_stats()
        out[name] = [removed, digest(core, now), stats["events_by_type"], core.rain_by_bucket(format_ts(START)),
                     hashlib.sha256(json.dumps([core.events(limit=200), core.camera_health_brief(format_ts(START)),
                                                core.vehicles_present(end)]).encode()).hexdigest()]

    for name, since, until, prefix in (
            ("sparse", START + 8 * hour, START + 20 * hour, "vision."),
            ("type prefix, buckets cut", START + 0.12 * hour, START + 5.61 * hour, "weather."),
            ("a prefix of no type", START, end, "nothing."), ("a prefix outside ASCII", START, end, "w\u00e9"),
            ("dense, buckets cut", START + 6.05 * hour, START + 23.4 * hour, ""),
            ("empty range", START - 48 * hour, START - 24 * hour, ""),
            ("no width", START + 30 * hour, START + 30 * hour, "")):
        note(name, core.delete_events(end, "bench", since=format_ts(since), until=format_ts(until), prefix=prefix))
    for name, after in (("sweep with nothing to do", 0), ("sweep of short data", 7.5), ("sweep half-way", 88.5),
                        ("sweep of everything", 800)):
        note(name, core.apply_retention(end + timedelta(days=after)))
    core.close()
    print(json.dumps(out))


# -- the parent -------------------------------------------------------------------------------------------------
def child(tree: Path, *args: str) -> dict:
    env = {**os.environ, "PYTHONPATH": tree_path(tree)}
    where = subprocess.run([sys.executable, "-c", "import signalweave_core as c; print(c.__file__)"], env=env,
                           check=True, capture_output=True, text=True).stdout
    if not Path(where.strip()).is_relative_to(tree):
        sys.exit(f"the child would import {where.strip()}, not the version in {tree}")
    done = subprocess.run([sys.executable, __file__, "--child", *args], env=env, stdout=subprocess.PIPE, text=True)
    if done.returncode:
        sys.exit(f"{args[0]} failed with the core of {tree}")
    return json.loads(done.stdout.splitlines()[-1])


def on_copy(tree: Path, source: str, tmp: str, what: str, arg: str) -> dict:
    with tempfile.TemporaryDirectory(dir=tmp) as fresh:
        path = os.path.join(fresh, "core.db")
        shutil.copyfile(source, path)
        return child(tree, what, path, arg)


def show(samples: dict[str, list[dict]]) -> None:
    for key, label in MEASURES:
        print(f"  {label}")
        for name, runs in samples.items():
            values = [r[key] for r in runs if key in r]
            if values:
                low, _, high = quantiles(values, n=4, method="inclusive") if len(values) > 1 else values * 3
                print(f"    {name:10} median {median(values):8.3f}   middle half {low:.3f} to {high:.3f}   "
                      f"min {min(values):.3f}   max {max(values):.3f}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default=BASE, help="git revision to compare with (default: %(default)s)")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--delete-days", type=int, default=7, help="delete this many of the newest days")
    ap.add_argument("--prefix", default="", help="delete only this type prefix")
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--db", help="keep the database here and reuse it if present (same --days and --seed)")
    ap.add_argument("--costs", action="store_true", help="also time --base without each index and the trigger")
    a = ap.parse_args()
    if not 1 <= a.days <= MAX_DAYS or not 1 <= a.delete_days <= a.days or a.repeats < 1:
        ap.error(f"--days is 1 to {MAX_DAYS}, --delete-days no more than that, --repeats at least 1")
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve() / "base"
        base.mkdir()
        packed = subprocess.run(["git", "-C", str(ROOT), "archive", a.base, "packages", "apps", "adapters",
                                 "simulations"], check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(base)], input=packed, check=True)
        small, source = os.path.join(tmp, "small.db"), a.db or os.path.join(tmp, "source.db")
        child(base, "build", small, json.dumps([TILE_DAYS, a.seed]))
        old, new = (on_copy(tree, small, tmp, "cases", str(TILE_DAYS)) for tree in (base, ROOT))
        for name in old:
            print(f"{'same   ' if old[name] == new[name] else 'DIFFERS'} {name}: removed {old[name][0]}")
        if old != new:
            return 1
        if not os.path.exists(source):
            print("built", child(base, "build", source, json.dumps([a.days, a.seed])))
        spec = {"days": a.days, "delete_days": a.delete_days, "prefix": a.prefix, "writer": True}
        samples: dict[str, list[dict]] = {a.base: [], "this tree": []}
        load = os.getloadavg()
        for turn in range(a.repeats):
            order = [(a.base, base), ("this tree", ROOT)]
            for name, tree in order[::-1] if turn % 2 else order:
                samples[name].append(on_copy(tree, source, tmp, "delete", json.dumps(spec)))
        runs = [r for group in samples.values() for r in group]
        print(f"deleted {runs[0]['removed']} events of the last {a.delete_days} of {a.days} days"
              f"{f', prefix {a.prefix}' if a.prefix else ''}; {a.repeats} runs each, alternating; load "
              f"{load[0]:.0f} before, {os.getloadavg()[0]:.0f} after, {os.cpu_count()} cores")
        show(samples)
        for key in ("delete_s", "cpu_s", "wait_s"):
            ratios = [n[key] / o[key] for o, n in zip(*samples.values(), strict=True)]
            print(f"  {key}, this tree / {a.base} in the same round: median {median(ratios):.2f}, "
                  f"{min(ratios):.2f} to {max(ratios):.2f}")
        lost, retries = sum(r["lost"] for r in runs), sum(r["retries"] for r in runs)
        alike = len({(r["removed"], r["digest"]) for r in runs}) == 1
        print(f"  database contents after every run: {'the same' if alike else 'DIFFERENT'}; "
              f"events of the writer lost: {lost}, offered again: {retries}")
        kept = {name: sum(r["left_mb"] > r["wal_mb"] / 2 for r in group) for name, group in samples.items()}
        print(f"  runs whose WAL still held the deleted rows: {kept}")
        if a.costs:
            sql = "SELECT name FROM sqlite_master WHERE tbl_name='events' AND sql IS NOT NULL AND type!='table'"
            import sqlite3
            with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as db:
                parts = sorted(n for n, in db.execute(sql) if n not in ("ix_events_ts", "rollup_weather_add"))
            timing: dict[str, list[dict]] = {part: [] for part in ["", *parts]}
            for turn in range(a.repeats):
                for part in list(timing)[::-1] if turn % 2 else list(timing):
                    timing[part].append(on_copy(base, source, tmp, "delete",
                                                json.dumps({**spec, "writer": False, "without": part})))
            print(f"cost of each part in {a.base}, no writer (ix_events_ts finds the rows, so it is not removed)")
            whole = median(r["cpu_s"] for r in timing[""])
            for part, group in timing.items():
                cpu, wall = [r["cpu_s"] for r in group], [r["delete_s"] for r in group]
                print(f"  {'without ' + part if part else 'as it is':38} CPU {median(cpu):.3f} "
                      f"({min(cpu):.3f} to {max(cpu):.3f}), adds {whole - median(cpu):+.3f}; wall {median(wall):.3f} "
                      f"({min(wall):.3f} to {max(wall):.3f}); WAL {median(r['wal_mb'] for r in group):.0f} MB")
        return 0 if alike and not lost and not kept["this tree"] else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        what, path, arg = sys.argv[2:5]
        parsed = json.loads(arg)
        if what == "build":
            build(path, *parsed)
        elif what == "cases":
            cases(path, parsed)
        elif what == "write":
            write_until_told(path, START + timedelta(days=parsed["days"]))
        else:
            delete_once(path, parsed)
    else:
        sys.exit(main())
