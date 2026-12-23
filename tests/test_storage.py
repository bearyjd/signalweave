"""The storage seam (ADR-0017): SQLite by default; PostgreSQL (tests/test_postgres.py) needs its driver."""
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from signalweave_core import CoreService, storage
from signalweave_core.mqtt_ingest import handle
from signalweave_core.storage import SqliteStorage, StorageNotSupported, StoredStateUnreadable, open_storage
from signalweave_edge import Spool
from signalweave_events import make_event

NOW = datetime(2026, 1, 6, tzinfo=timezone.utc)
TOPIC = "signalweave/v1/node/events"
SQLITE_FILE = pytest.mark.sqlite_only(reason="damages or limits a SQLite file")


@pytest.mark.parametrize("target", ["postgres://u@h/db", "postgresql://u@h/db", "PostgreSQL://u@h/db"])
def test_a_postgresql_address_is_refused_without_the_driver(target, monkeypatch):
    monkeypatch.setitem(sys.modules, "signalweave_core.storage_pg", None)  # what a missing psycopg looks like
    with pytest.raises(StorageNotSupported, match="pg"):
        CoreService(target)


def test_sqlite_storage_reports_size_and_transient_errors():
    store = open_storage(":memory:", "CREATE TABLE t (a INTEGER);")
    assert store.size_bytes() > 0
    assert sqlite3.OperationalError in store.transient_errors
    store.scrub_journal()
    store.close()


def test_core_exposes_the_storage_and_its_connection(tmp_path):
    core = CoreService(str(tmp_path / "c.db"))
    assert core.db is core.storage.connection
    assert core.storage_stats()["database_bytes"] == core.storage.size_bytes()
    core.close()


# -- a store that fails is not a bad event: nothing it did not store may be acknowledged ------------------
def event(n: int, **changes):
    fields = dict(sensor_id="wx", node_id="node", event_type="weather.observation", adapter="test", when=NOW,
                  synthetic=True, event_id=f"event-{n:06d}", metadata={"temp_c": 2, "raining": True})
    return make_event(**{**fields, **changes})


def deliver(core, spool) -> int:
    """What the edge and core do with everything waiting in the spool; returns how many were acknowledged."""
    acks = []
    for _, payload in spool.pending():
        try:
            ack = handle(core, TOPIC, payload.encode(), NOW)
        except Exception:  # noqa: BLE001 - as on_message: logged, not acknowledged
            continue
        if ack:
            acks.append(json.loads(ack[1])["event_id"])
    return spool.confirm(acks)


def overwrite_root_page(path, name: str) -> None:
    with closing(sqlite3.connect(path)) as db:
        (root,) = db.execute("SELECT rootpage FROM sqlite_master WHERE name=?", (name,)).fetchone()
        (size,) = db.execute("PRAGMA page_size").fetchone()
    with open(path, "r+b") as f:
        f.seek((root - 1) * size)
        f.write(b"\xff" * size)


@SQLITE_FILE
@pytest.mark.parametrize("profile", ["production", "simulation"])
@pytest.mark.parametrize("damaged", ["ix_events_type_ts", "events", "rollup_weather"])
def test_an_event_a_damaged_database_did_not_store_stays_in_the_spool(tmp_path, damaged, profile):
    path, spool = tmp_path / "core.db", Spool(str(tmp_path / "spool.db"))
    core = CoreService(str(path), profile=profile)
    for n in range(5):
        spool.enqueue(event(n))
    assert deliver(core, spool) == 5 and spool.backlog() == 0
    core.close()
    overwrite_root_page(path, damaged)
    core = CoreService(str(path), profile=profile)
    spool.enqueue(event(5))
    with pytest.raises(sqlite3.DatabaseError, match="malformed"):
        handle(core, TOPIC, json.dumps(event(5).to_dict()).encode(), NOW)
    assert deliver(core, spool) == 0 and core.counters["rejected"] == 0
    assert [json.loads(p)["event_id"] for _, p in spool.pending()] == ["event-000005"]  # content and all
    core.close()
    good = CoreService(str(tmp_path / "good.db"), profile=profile)
    assert deliver(good, spool) == 1 and [e["event_id"] for e in good.events()] == ["event-000005"]
    good.close()


@SQLITE_FILE
def test_an_event_a_full_database_did_not_store_stays_in_the_spool(tmp_path):
    core, spool = CoreService(str(tmp_path / "core.db")), Spool()
    core.db.execute(f"PRAGMA max_page_count={core.db.execute('PRAGMA page_count').fetchone()[0]}")
    for n in range(200):
        spool.enqueue(event(n))
    stored = deliver(core, spool)
    assert 0 < stored < 200 and spool.backlog() == 200 - stored == 200 - len(core.events())
    core.db.execute("PRAGMA max_page_count=1000000")
    assert deliver(core, spool) == 200 - stored and len(core.events()) == 200 and core.verify_rollups()
    core.close()


def test_unreadable_consent_records_do_not_reject_events():
    core = CoreService()
    with core.db:
        core.db.execute(core.storage.upsert_setting_sql, ("consents", '{"node/wx": {"state": "act'))
    raw = json.dumps(event(1).to_dict()).encode()
    with pytest.raises(StoredStateUnreadable):
        handle(core, TOPIC, raw, NOW)
    assert core.counters["rejected"] == 0 and core.events() == []
    with core.db:
        core.db.execute(core.storage.upsert_setting_sql, ("consents", "{}"))
    assert json.loads(handle(core, TOPIC, raw, NOW)[1])["outcome"] == "accepted"
    core.close()


@SQLITE_FILE
@pytest.mark.parametrize("ts", [b"2026-01-05T23:00:00.000000Z", "2026-01-0\x15T23:00:00.000000Z", 7])
def test_an_unreadable_withdrawal_notice_does_not_reject_events(ts):
    def seen(n, **metadata):
        return event(n, event_type="presence.enrolled_device", metadata={"enrollment_ref": "enr-0001", **metadata})
    core, spool = CoreService(), Spool()
    spool.enqueue(seen(1, withdrawn=True, present=False))
    assert deliver(core, spool) == 1 and core.counters["accepted"] == 1
    with core.db:
        core.db.execute("UPDATE presence_withdrawals SET ts=?", (ts,))
    late = seen(2, present=True)
    spool.enqueue(late)
    with pytest.raises(StoredStateUnreadable):
        handle(core, TOPIC, json.dumps(late.to_dict()).encode(), NOW)
    assert deliver(core, spool) == 0 and spool.backlog() == 1 and core.counters["rejected"] == 0
    core.close()


HOSTILE = {  # each gets past the schema in the lab profile and makes core raise something
    "a value that cannot be bound": event(1, event_type="presence.enrolled_device",
                                         metadata={"enrollment_ref": {"a": 1}, "present": True}),
    "a withdrawal that cannot be bound": event(2, event_type="presence.enrolled_device",
                                              metadata={"enrollment_ref": ["a"], "withdrawn": True}),
    "an integer over 64 bits": event(3, event_type="node.command", metadata={"seq": 10**30, "result": "applied"}),
    "a missing key": event(4, event_type="presence.enrolled_device", metadata={"present": True}),
    "a number that is none": event(5, event_type="node.command", metadata={"seq": "x", "result": "applied"}),
}


# PostgreSQL has numbers over 64 bits, and its driver binds a list: for that store there is nothing wrong with these
FINE_ON_POSTGRES = {"a withdrawal that cannot be bound", "an integer over 64 bits"}


@pytest.mark.parametrize("what", HOSTILE)
def test_an_event_that_is_itself_bad_is_still_rejected_and_acknowledged(what):
    core, spool = CoreService(profile="lab"), Spool()
    spool.enqueue(HOSTILE[what])
    assert deliver(core, spool) == 1 and spool.backlog() == 0  # not offered again
    if core.storage.name == "postgres" and what in FINE_ON_POSTGRES:
        assert core.counters["rejected"] == 0 and len(core.events()) == 1
        core.close()
        return
    assert core.counters["rejected"] == 1 and core.audit_log()[-1][1] == "reject.invalid"
    spool.enqueue(event(9))
    assert deliver(core, spool) == 1 and core.counters["accepted"] == 1  # and core carries on
    core.close()


def test_deep_nesting_is_rejected_and_acknowledged():
    core = CoreService(profile="lab")
    raw = json.dumps(event(1, metadata={"raining": 0}).to_dict()).replace(
        '"raining": 0', '"raining": ' + "[" * 3000 + "]" * 3000).encode()
    assert json.loads(handle(core, TOPIC, raw, NOW + timedelta(seconds=1))[1])["outcome"] == "rejected"
    core.close()


@pytest.mark.parametrize(("exc", "fault"), [
    (sqlite3.DatabaseError("database disk image is malformed"), True), (sqlite3.OperationalError("full"), True),
    (sqlite3.InternalError("x"), True), (MemoryError(), True), (sqlite3.ProgrammingError("binding"), False),
    (sqlite3.DataError("too big"), False), (sqlite3.IntegrityError("NOT NULL"), False), (OverflowError(), False),
    (ValueError(), False)])
def test_which_sqlite_errors_are_faults_of_the_store(exc, fault):
    assert SqliteStorage.is_fault(SqliteStorage, exc) is fault


@pytest.mark.parametrize(("state", "base", "fault"), [
    ("XX001", "InternalError", True), ("XX002", "InternalError", True), ("25006", "InternalError", True),
    ("53100", "OperationalError", True), ("57P01", "OperationalError", True), ("42P01", "ProgrammingError", True),
    ("42501", "ProgrammingError", True), ("54000", "OperationalError", False), ("42883", "ProgrammingError", False),
    ("22P05", "DataError", False), ("23502", "IntegrityError", False)])
def test_which_postgresql_errors_are_faults_of_the_store(state, base, fault, monkeypatch):
    """No server needed. Without the driver its class tree is stood in for (the same names and bases)."""
    try:
        import psycopg
        exc = psycopg.errors.lookup(state)("x")
    except ImportError:
        top = type("DatabaseError", (Exception,), {})
        names = ("InternalError", "OperationalError", "ProgrammingError", "DataError", "IntegrityError")
        psycopg = SimpleNamespace(DatabaseError=top, Connection=object, Cursor=object,
                                  **{n: type(n, (top,), {}) for n in names})
        monkeypatch.setitem(sys.modules, "psycopg", psycopg)
        monkeypatch.setitem(sys.modules, "psycopg.conninfo", SimpleNamespace())
        monkeypatch.delitem(sys.modules, "signalweave_core.storage_pg", raising=False)
        exc = type("Error" + state, (getattr(psycopg, base),), {"sqlstate": state})("x")
    from signalweave_core.storage_pg import PgStorage
    assert isinstance(exc, getattr(psycopg, base))
    assert PgStorage.is_fault(PgStorage, exc) is fault
    if isinstance(psycopg, SimpleNamespace):
        del sys.modules["signalweave_core.storage_pg"]  # it was built on the stand-in


# -- the schema marker (ADR-0026) ------------------------------------------------------------------------
OLD_DATABASE = Path(__file__).parent / "golden" / "core_78a4267.sql"  # made by the code from before the marker


def marker(core):
    row = core.db.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()
    return row and row[0]


@SQLITE_FILE
@pytest.mark.parametrize("backfill", [True, False])  # core, the API
def test_a_database_from_before_the_marker_opens_and_is_marked(tmp_path, backfill):
    path = tmp_path / "core.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(OLD_DATABASE.read_text())
        assert not db.execute("SELECT 1 FROM settings WHERE key='schema_version'").fetchone()
    core = CoreService(str(path), backfill=backfill)
    assert marker(core) == str(storage.SCHEMA_VERSION) and len(core.events()) == 3
    assert core.verify_audit() and core.verify_rollups() and core.retention.days["standard"] == 77
    core.close()


@pytest.mark.parametrize("stored", ["2", "99", "0x1", "", "-1", "\u0662", "9" * 5000])
def test_older_code_refuses_a_database_of_a_newer_schema(tmp_path, stored):
    path = str(tmp_path / "core.db")
    core = CoreService(path)
    assert marker(core) == "1"
    with core.db:
        core.db.execute("UPDATE settings SET value=? WHERE key='schema_version'", (stored,))
        core.db.execute("DELETE FROM settings WHERE key='rollup_weather'")
    core.close()
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    for backfill in (True, False):
        with pytest.raises(storage.SchemaTooNew, match="a newer version wrote it. Nothing was changed"):
            CoreService(path, backfill=backfill)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


@SQLITE_FILE
@pytest.mark.parametrize("module, says", [("signalweave_core.mqtt_ingest", "core did not start: "),
                                          ("signalweave_api.main", "the API did not start: ")])
def test_a_service_ends_with_one_clear_message_on_a_newer_schema(tmp_path, module, says):
    core = CoreService(str(tmp_path / "core.db"))
    with core.db:
        core.db.execute("UPDATE settings SET value='2' WHERE key='schema_version'")
    core.close()
    done = subprocess.run([sys.executable, "-m", module], capture_output=True, text=True, timeout=60, env={
        **os.environ, "PYTHONPATH": os.pathsep.join(sys.path), "SW_DB_PATH": str(tmp_path / "core.db"),
        "SW_AUTH_DB": str(tmp_path / "auth.db")})
    assert done.returncode == 1 and len(done.stderr.strip().splitlines()) == 1, done.stderr
    assert done.stderr.startswith(says + "this database has schema version 2 and this version of SignalWeave reads up "
                                         "to 1")
