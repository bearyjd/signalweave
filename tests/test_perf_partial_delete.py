"""Partial deletes correct the rain rollup in one statement instead of once per event. Nothing else may change.

tests/golden/perf_partial_delete.json was recorded from the code before the change (78a4267). To record it again
after an intended change of output, run with SW_RECORD_GOLDEN=1 and review the diff."""
import hashlib
import json
import os
import random
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_core import CoreService, service
from signalweave_events import format_ts, make_event

GOLDEN = Path(__file__).parent / "golden" / "perf_partial_delete.json"
T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)
NOW = T0 + timedelta(days=3)
HOUR = timedelta(hours=1)
TABLES = {"events": "SELECT event_id, ts, node_id, sensor_id, event_type, stage, zone, retention, privacy, synthetic, "
                    "received_at, body FROM events ORDER BY node_id, event_id",
          "rollup": "SELECT bucket, observations, raining FROM rollup_weather ORDER BY bucket",
          "withdrawals": "SELECT node_id, ref, ts FROM presence_withdrawals ORDER BY node_id, ref",
          "audit": "SELECT at, kind, detail, hash FROM audit ORDER BY id"}


def put(core, n, when, kind, meta, *, synthetic, retention="standard"):
    event = make_event(sensor_id="sim" if synthetic else "real", node_id="n", event_type=kind, adapter="a", when=when,
                       synthetic=synthetic, metadata=meta, event_id=f"{n:032x}", retention_category=retention)
    assert core.ingest(json.dumps(event.to_dict()), when) == "accepted"


def fill(core, hours=72):
    """Real and simulated events mixed, several in each 15-minute bucket."""
    core.throwaway_data()
    rng, n = random.Random(5), 0
    for minute in range(0, hours * 60, 4):
        when = T0 + timedelta(minutes=minute, seconds=rng.randrange(200))
        real = rng.random() < 0.5
        flag = rng.choice([{"raining": True}, {"raining": False}, {"raining": False}, {}])
        events = [("weather.observation", {"temp_c": 1.5, **flag}, rng.choice(["standard", "short", "ephemeral"]))]
        if minute % 60 == 0:
            events += [("sensor.health", {"state": "ok", "poll_ms": 1.5}, "standard"),
                       ("gps.fix", {"fix": "3d"}, "standard"),
                       ("vision.vehicle.entered", {"track_id": f"t{n}", "category": "suv"}, "standard")]
        for kind, meta, retention in events:
            n += 1
            put(core, n, when, kind, meta, synthetic=not real, retention=retention)


def tables(core):
    return {name: [tuple(r) for r in core.db.execute(sql)] for name, sql in TABLES.items()}


def remove(core, since, until, prefix=""):
    return core.delete_events(NOW, "ann", since=format_ts(since), until=format_ts(until), prefix=prefix)


CASES = [("empty range", T0 - 9 * HOUR, T0 - HOUR, ""), ("no width", T0 + HOUR, T0 + HOUR, ""),
         ("no such type", T0, NOW, "nothing."), ("prefix outside ASCII", T0, NOW, "w\u00e9"),
         ("sparse", T0 + 3 * HOUR, T0 + 9 * HOUR, "vision."),
         ("cuts one bucket", T0 + 30 * HOUR + timedelta(minutes=16), T0 + 30 * HOUR + timedelta(minutes=25), ""),
         ("type prefix, cuts buckets", T0 + 0.11 * HOUR, T0 + 6.4 * HOUR, "weather."),
         ("dense, cuts buckets", T0 + 10.13 * HOUR, T0 + 26.9 * HOUR, "")]


def test_results_match_the_recorded_output(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api import app as api
    from signalweave_api.auth import AuthStore

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(api, "datetime", Fixed)
    db, auth, password = str(tmp_path / "core.db"), str(tmp_path / "auth.db"), "correct horse battery"
    core = CoreService(db)
    fill(core)
    AuthStore(auth).set_user("admin", password, "admin")  # a viewer is not shown every zone
    client = TestClient(api.create_app(db, auth, secure_cookie=False), base_url="http://localhost")
    client.post("/api/login", json={"username": "admin", "password": password},
                headers={"x-signalweave": "1"}).raise_for_status()
    got = {}

    def note(name, removed):
        assert core.verify_rollups() and core.verify_audit()
        state = tables(core)
        summary = [client.get(f"/api/summary?days=35&tz=UTC{source}").raise_for_status().json()
                   for source in ("", "&source=real", "&source=simulated")]
        got[name] = {"removed": removed, "left": len(state["events"]), "buckets": len(state["rollup"]),
                     "summary": hashlib.sha256(json.dumps(summary, sort_keys=True).encode()).hexdigest(),
                     **{k: hashlib.sha256(repr(v).encode()).hexdigest() for k, v in state.items() if k != "audit"},
                     # the sign-in above is audited with the wall clock, and every later hash follows from it
                     "audit": [[at, kind, json.loads(detail)] for at, kind, detail, _ in state["audit"]
                               if kind != "auth.login"]}

    note("before", 0)
    for name, *args in CASES:
        note(name, remove(core, *args))
    note("sweep with nothing to do", core.apply_retention(T0))
    note("partial sweep", core.apply_retention(NOW + timedelta(days=5)))
    note("later partial sweep", core.apply_retention(NOW + timedelta(days=88)))
    if os.environ.get("SW_RECORD_GOLDEN") == "1":
        GOLDEN.write_text(json.dumps(got, indent=1) + "\n")
    expected = json.loads(GOLDEN.read_text())
    assert list(got) == list(expected)
    for name in expected:
        assert got[name] == expected[name], name
    assert all(got[name]["removed"] for name, *_ in CASES[4:])
    assert got["partial sweep"]["removed"] and got["later partial sweep"]["removed"]
    assert got["later partial sweep"]["left"]


@pytest.mark.parametrize("seed", range(4))
def test_the_rollup_is_what_the_trigger_would_have_left(seed):
    """Also for bodies that no ingest accepts, and for a rollup that core has not filled yet."""
    rng = random.Random(seed)
    bodies = [json.dumps({"metadata": {"raining": f}}) for f in (True, True, False, 1, 0, 2.5, "", "no", [], {}, None)]
    rows = [(f"e{i}", (T0 + timedelta(seconds=rng.randrange(7200))).strftime("%Y-%m-%dT%H:%M:%S.000000Z"), "n", "s",
             rng.choice(["weather.observation"] * 3 + ["gps.fix"]), "normalized", None, "standard", "public", i % 2,
             format_ts(T0), rng.choice([*bodies, "not json", "[1]", '{"metadata": 3}'])) for i in range(400)]
    cut = [T0 + timedelta(seconds=s) for s in (rng.randrange(900, 3000), rng.randrange(4500, 6900))]
    new, trigger = CoreService(), CoreService()
    for core in (new, trigger):
        with core.db:
            core.db.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            if seed % 2:  # an old database that only the API has opened: totals of some of the events
                core.db.execute("DELETE FROM rollup_weather WHERE bucket<?", ("2026-01-05T00:45",))
                core.db.execute("UPDATE rollup_weather SET observations=3, raining=1 WHERE bucket<?",
                                ("2026-01-05T01:10",))
    removed = remove(new, *cut)
    with trigger.db:
        args = [c.strftime("%Y-%m-%dT%H:%M:%S.000000Z") for c in cut]
        assert removed == trigger.db.execute("DELETE FROM events WHERE ts>=? AND ts<?", args).rowcount > 50
    assert tables(new)["rollup"] == tables(trigger)["rollup"] != []
    assert tables(new)["events"] == tables(trigger)["events"]


class FailsAt:
    """The connection, except that statement number `step` of the first transaction raises instead of running."""

    def __init__(self, db, step):
        self.db, self.step, self.inside, self.blocks, self.failed = db, step, False, 0, None

    def __getattr__(self, name):
        return getattr(self.db, name)

    def __enter__(self):
        self.blocks += 1
        self.inside = self.blocks == 1
        return self.db.__enter__()

    def __exit__(self, *exc):
        self.inside = False
        return self.db.__exit__(*exc)

    def execute(self, sql, *args):
        if self.inside:
            self.step -= 1
            if self.step == 0:
                self.failed = sql
                raise sqlite3.OperationalError("disk I/O error (injected)")
        return self.db.execute(sql, *args)


def schema(db):
    return db.execute("SELECT type, name, sql FROM sqlite_master ORDER BY 1, 2").fetchall()


OPERATIONS = {"range": lambda core: remove(core, T0 + 2.1 * HOUR, T0 + 8.3 * HOUR),
              "prefix": lambda core: remove(core, T0 + 2.1 * HOUR, T0 + 8.3 * HOUR, "weather."),
              "partial sweep": lambda core: core.apply_retention(NOW + timedelta(days=5)),
              "full sweep": lambda core: core.apply_retention(NOW + timedelta(days=900))}


@pytest.mark.sqlite_only("the set-based correction and its transactional DDL are SQLite only")
@pytest.mark.parametrize("operation", OPERATIONS)
def test_a_failure_at_any_statement_or_at_the_commit_restores_everything(tmp_path, operation):
    core = CoreService(str(tmp_path / "core.db"))
    fill(core, 24)
    db, run, before = core.db, OPERATIONS[operation], (tables(core), schema(core.db))
    cache = db.execute("PRAGMA cache_size").fetchone()
    other = sqlite3.connect(tmp_path / "core.db", timeout=0)

    def restored():
        assert (tables(core), schema(db)) == before
        assert not db.in_transaction and db.execute("PRAGMA cache_size").fetchone() == cache
        other.execute("BEGIN IMMEDIATE")  # the write lock is free again
        other.rollback()

    db.set_authorizer(lambda op, what, *_: sqlite3.SQLITE_DENY
                      if op == sqlite3.SQLITE_TRANSACTION and what == "COMMIT" else sqlite3.SQLITE_OK)
    with pytest.raises(sqlite3.DatabaseError, match="authorized"):
        run(core)
    db.set_authorizer(None)
    restored()

    failed = []
    for step in range(1, 100):
        core.db = FailsAt(db, step)
        try:
            run(core)
            break
        except sqlite3.OperationalError:
            failed.append(core.db.failed)
        finally:
            core.db = db
        restored()
    assert core.verify_rollups() and core.verify_audit() and tables(core) != before[0]
    assert schema(db) == before[1] and db.execute("PRAGMA secure_delete").fetchone() == (1,)
    for part in ("DROP TRIGGER", "DELETE FROM events", "DELETE FROM rollup_weather", "CREATE TRIGGER"):
        assert any(part in sql for sql in failed), part
    assert operation == "full sweep" or any(sql.startswith("UPDATE rollup_weather") for sql in failed)
    core.close()
    other.close()


@pytest.mark.sqlite_only("reads the SQLite file and its WAL")
def test_a_large_delete_leaves_no_payload_in_the_file_or_the_wal(tmp_path):
    """Enough rows that freed pages, partly emptied pages and overflow pages are all among those cleaned."""
    core = CoreService(str(tmp_path / "core.db"))
    with core.db:
        for i in range(6000):
            when = (T0 + timedelta(seconds=i)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
            mark = f"payload-{'gone' if i >= 1500 else 'kept'}-{i}"
            body = json.dumps({"metadata": {"raining": i % 3 == 0}, "note": mark * (300 if i % 50 == 0 else 3)})
            core.db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (f"{mark}-id", when, "n", "s", "weather.observation" if i % 2 else "gps.fix", "normalized",
                             None, "standard", "public", 1, when, body))

    def files():
        return b"".join((tmp_path / name).read_bytes() for name in ("core.db", "core.db-wal"))

    assert b"payload-gone" in files()
    assert core.db.execute("PRAGMA secure_delete").fetchone() == (1,)
    assert remove(core, T0 + timedelta(seconds=1500), T0 + 9 * HOUR) == 4500
    assert b"payload-gone" not in files() and b"payload-kept" in files()
    assert (tmp_path / "core.db-wal").stat().st_size == 0
    assert core.db.execute("UPDATE events SET received_at=ts").rowcount == 1500
    core.db.commit()
    assert core.apply_retention(T0 + timedelta(days=90, seconds=750)) == 750  # the same path, from the sweep
    data = files()
    assert not any(f"payload-kept-{i}-id".encode() in data for i in range(750))
    assert f"payload-kept-{750}-id".encode() in data and core.verify_rollups()
    core.close()


@pytest.mark.sqlite_only("SQLite's checkpoint lock")
@pytest.mark.parametrize("operation", ["range", "partial sweep"])
def test_a_checkpoint_of_another_process_cannot_keep_deleted_rows_in_the_wal(tmp_path, operation):
    """SQLite refuses the truncation at once while another connection checkpoints; core has to ask again. The other
    one holds the lock here because it waits for a reader, gives up, and leaves the WAL as it was."""
    path = str(tmp_path / "core.db")
    core = CoreService(path)
    fill(core, 24)
    core.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    ids = {r[0] for r in core.db.execute("SELECT event_id FROM events")}
    reader = sqlite3.connect(path, check_same_thread=False)
    other = sqlite3.connect(path, timeout=0.5, check_same_thread=False)
    results = []

    def checkpoint():
        results.append(other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])
        reader.rollback()

    thread = threading.Thread(target=checkpoint)

    def trace(sql):
        if sql.startswith("PRAGMA wal_checkpoint") and not thread.ident:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM events").fetchone()
            thread.start()
            time.sleep(0.2)  # by now it waits for the reader, holding the checkpoint lock

    core.db.set_trace_callback(trace)
    assert OPERATIONS[operation](core)
    core.db.set_trace_callback(None)
    thread.join()
    assert results == [1], "the other checkpoint was meant to give up"
    assert (tmp_path / "core.db-wal").stat().st_size == 0
    data, left = (tmp_path / "core.db").read_bytes(), {r[0] for r in core.db.execute("SELECT event_id FROM events")}
    # the bodies: SQLite can leave a copy of a key in an index page it has rearranged, more so with ids in sequence
    assert ids - left and not any(f'"event_id": "{event_id}"'.encode() in data for event_id in ids - left)
    assert all(f'"event_id": "{event_id}"'.encode() in data for event_id in left)
    for connection in (reader, other):
        connection.close()
    core.close()


@pytest.mark.sqlite_only("SQLite's checkpoint lock")
def test_a_wal_that_stays_in_use_is_reported_and_truncated_soon_after(tmp_path, monkeypatch, caplog):
    core = CoreService(str(tmp_path / "core.db"))
    fill(core, 12)
    monkeypatch.setattr(service, "SCRUB_WAIT_S", 0.05)
    monkeypatch.setattr(service, "SCRUB_RETRY_S", (0.05,) * 600, raising=False)
    reader = sqlite3.connect(tmp_path / "core.db")
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM events").fetchone()
    assert remove(core, T0, T0 + 4 * HOUR) and "write-ahead log is in use" in caplog.text
    wal = tmp_path / "core.db-wal"
    assert b'"event_id"' in wal.read_bytes()  # what the warning is about
    (thread,) = [t for t in threading.enumerate() if t.name == "wal-truncate"]
    time.sleep(0.3)
    assert thread.is_alive() and wal.stat().st_size
    reader.close()
    thread.join(60)
    assert not thread.is_alive() and wal.stat().st_size == 0
    core.close()


@pytest.mark.sqlite_only("SQLite's checkpoint lock")
def test_the_wait_for_the_wal_is_limited_in_total(tmp_path, monkeypatch):
    """The lock is freed shortly before the time is up, with a reader still open: the last checkpoint must not wait
    for that reader with the whole busy timeout of the connection (10 s)."""
    path = str(tmp_path / "core.db")
    core = CoreService(path)
    fill(core, 12)
    monkeypatch.setattr(service, "SCRUB_WAIT_S", 2.0)
    monkeypatch.setattr(service, "SCRUB_RETRY_S", (), raising=False)
    reader = sqlite3.connect(path)
    other = sqlite3.connect(path, timeout=1, check_same_thread=False)
    thread = threading.Thread(target=lambda: other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
    began = []

    def trace(sql):
        if sql.startswith("PRAGMA wal_checkpoint") and not thread.ident:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM events").fetchone()
            thread.start()
            time.sleep(0.2)  # by now it waits for the reader, holding the checkpoint lock
            began.append(time.monotonic())

    core.db.set_trace_callback(trace)
    assert remove(core, T0, T0 + 4 * HOUR)
    waited = time.monotonic() - began[0]
    core.db.set_trace_callback(None)
    thread.join()
    assert waited < 8
    assert core.db.execute("PRAGMA busy_timeout").fetchone() == (10000,)
    for connection in (reader, other):
        connection.close()
    core.close()


@pytest.mark.sqlite_only("SQLite's checkpoint lock")
def test_later_truncations_do_not_create_a_database_that_is_gone(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "SCRUB_RETRY_S", (0, 0))
    service._keep_truncating(str(tmp_path / "gone.db"))
    assert not list(tmp_path.iterdir())


@pytest.mark.sqlite_only("SQLite's writer lock and transactional DDL")
def test_no_other_connection_can_write_while_the_trigger_is_gone(tmp_path):
    path = str(tmp_path / "core.db")
    core = CoreService(path)
    fill(core, 6)
    other = sqlite3.connect(path, timeout=0)
    raw = "DELETE FROM events WHERE ts<? AND event_type='weather.observation'"
    other.execute(raw, ("2026",))  # prepared and cached before the trigger goes away
    other.commit()
    refused, seen = [], []

    def trace(sql):  # an exception in here would be swallowed: collect, and check afterwards
        if sql.startswith(("DROP TRIGGER", "UPDATE rollup", "DELETE FROM events", "\nCREATE TRIGGER")):
            seen.append(other.execute("SELECT COUNT(*) FROM events").fetchone()[0])  # readers are not held up
            try:
                other.execute("BEGIN IMMEDIATE")
                other.rollback()
            except sqlite3.OperationalError as error:
                refused.append((sql.split()[0], str(error)))

    total = core.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    core.db.set_trace_callback(trace)
    assert remove(core, T0, T0 + 2.1 * HOUR)
    core.db.set_trace_callback(None)
    assert refused == [(verb, "database is locked") for verb in ("DROP", "UPDATE", "DELETE", "CREATE")]
    assert seen == [total] * 4
    with other:
        assert other.execute(raw, (format_ts(T0 + 4.1 * HOUR),)).rowcount  # its old statement fires the new trigger
    assert core.verify_rollups()
    other.close()
    core.close()


WRITE = """
import json, os, sys, time
from datetime import datetime, timedelta, timezone
from signalweave_core import CoreService
from signalweave_events import make_event
core, start, n = CoreService(sys.argv[1], backfill=False), datetime(2026, 1, 5, tzinfo=timezone.utc), 0
print("ready", flush=True)
while n < 600 or n < 12000 and not os.path.exists(sys.argv[1] + ".enough"):  # 12000: the times stay within the two days
    when = start + timedelta(days=n % 2, seconds=7 * n)  # every second event lies in the range being deleted
    event = make_event(sensor_id="w", node_id="writer", event_type="weather.observation", when=when, adapter="a",
                       synthetic=True, event_id=f"{n:032x}", metadata={"temp_c": 1.0, "raining": n % 3 == 0})
    try:
        assert core.ingest(json.dumps(event.to_dict()), start + timedelta(days=2)) == "accepted"
        n += 1
    except core.storage.transient_errors:  # not acknowledged: the edge offers it again
        core.db.rollback()
    if n > 600:
        time.sleep(0.01)  # so that two minutes fit into the two days
print("done", n, flush=True)
"""


@pytest.mark.sqlite_only("the writer is a process of its own, which opens the SQLite file")
def test_a_competing_writer_loses_nothing_and_leaves_the_rollup_right(tmp_path):
    path = str(tmp_path / "core.db")
    core = CoreService(path)
    fill(core, 20)
    mine = core.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}  # the same version of core
    writer = subprocess.Popen([sys.executable, "-c", WRITE, path], env=env, stdout=subprocess.PIPE, text=True)
    try:
        assert writer.stdout.readline() == "ready\n"
        removed = during = 0
        while writer.poll() is None:
            gone = remove(core, T0, T0 + 24 * HOUR)
            removed += gone
            during += gone > 0
            if during > 2:  # on a slow computer 600 events were written before the third delete
                (tmp_path / "core.db.enough").touch()
        done, written = writer.stdout.read().split()
        assert done == "done" and writer.returncode == 0
    finally:
        writer.kill()
        writer.wait()
    assert during > 2, "the deletes did not overlap with the writer"
    left, outside = core.db.execute("SELECT COUNT(*), COUNT(CASE WHEN ts>=? THEN 1 END) FROM events",
                                    ("2026-01-06",)).fetchone()
    written = int(written)
    assert outside == written // 2 and removed + left == mine + written
    assert core.verify_rollups() and core.verify_audit()
    assert sum(d["removed"] for _, kind, d in core.audit_log() if kind == "data.deleted") == removed
    core.close()
