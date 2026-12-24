"""The experimental PostgreSQL backend (ADR-0017) answers like SQLite on the same synthetic data.

Needs a server: set SW_TEST_PG_DSN to a `postgresql://` address of an account that may create databases
(tests/postgres_run.sh starts one from a local podman image). Without it, or without psycopg (the `pg` extra), the
tests that need a server are skipped. Each test makes and drops a database of its own."""
import json
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest
from signalweave_core import CoreService, cameras, history
from signalweave_core.arrivals import arrivals, coverage_json
from signalweave_events import format_ts, make_event, parse_ts
from signalweave_sim import Scenario, run_scenario

pytestmark = pytest.mark.sqlite_only("these compare a SQLite core with a PostgreSQL one; run them with SW_TEST_PG_DSN")
DSN = os.environ.get("SW_TEST_PG_DSN")
NEEDS_PG = pytest.mark.skipif(not DSN, reason="SW_TEST_PG_DSN is not set: PostgreSQL was not run")
T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)


@pytest.fixture
def pg_dsn():
    psycopg = pytest.importorskip("psycopg")
    if not DSN:
        pytest.skip("SW_TEST_PG_DSN is not set: PostgreSQL was not run")
    name = "swtest_" + uuid.uuid4().hex[:12]
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
    try:
        yield urlsplit(DSN)._replace(path="/" + name).geturl()
    finally:
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@pytest.fixture(scope="module")
def sim():
    """Two days of the simulated site, in arrival order."""
    res = run_scenario(Scenario(seed=7, days=2, nodes=("node-a", "node-b"), period_s=300, tick_s=300))
    bodies = [b for (b,) in res.core.db.execute("SELECT body FROM events ORDER BY rowid")]
    assert len(bodies) > 500 and {"weather.observation", "vision.vehicle.entered"} <= {
        json.loads(b)["event_type"] for b in bodies}
    return res, bodies


def pair(pg_dsn, sim):
    res, bodies = sim
    lite, pg = CoreService(), CoreService(pg_dsn)
    assert pg.storage.name == "postgres"
    for core in (lite, pg):
        for body in bodies:
            assert core.ingest(body, res.end) in ("accepted", "duplicate")
    return lite, pg, res.end


def every_page(core, sel, limit, newest_first, late=()):
    """All events of a selection by paging; `late` is stored after the first page."""
    out, at, more = [], None, True
    while more:
        page = history.page(core, sel, limit, newest_first=newest_first, position=at)
        out += [(page.late, e) for e in page.events]
        for body in late:
            assert core.ingest(body, T0 + timedelta(days=3)) == "accepted"
        late = ()
        at, more = page.position, page.more or not at
    return out


@NEEDS_PG
def test_the_event_history_pages_filters_and_exports_alike(pg_dsn, sim):
    lite, pg, _ = pair(pg_dsn, sim)
    since, until = format_ts(T0), format_ts(T0 + timedelta(days=1))
    some = lite.events(event_type="vision.vehicle.entered", limit=1)[0]
    late = [json.dumps({**some, "event_id": uuid.uuid4().hex, "timestamp": format_ts(T0 + timedelta(hours=h))})
            for h in (1, 1, 20)]
    for i, kw in enumerate(({}, {"event_type": "vision.vehicle.entered"}, {"zone": some["zone"]}, {"node": "node-b"},
                            {"sensor": some["sensor_id"], "exclude": ("sensor.",)}, {"synthetic": False})):
        sel = history.Selection(since, until, **kw)
        want = [e for b in history.batches(lite, sel, 17) for e in b]
        assert [e for b in history.batches(pg, sel, 17) for e in b] == want
        assert history.choices(pg, sel) == history.choices(lite, sel)
        assert history.page(pg, sel, 5).total == history.page(lite, sel, 5).total == len(want)
        for newest_first in (False, True):
            got = every_page(lite, sel, 37, newest_first)
            assert every_page(pg, sel, 37, newest_first) == got
            assert [e for _, e in got] == (want[::-1] if newest_first else want)
        assert want or i == 5
    sel = history.Selection(since, until)
    got = every_page(lite, sel, 37, False, late)
    assert every_page(pg, sel, 37, False, late) == got and sum(flag for flag, _ in got) == 3
    pg.close()


def rollup(core):
    return [tuple(r) for r in core.db.execute("SELECT bucket, observations, raining FROM rollup_weather ORDER BY 1")]


def same_answers(lite, pg, now):
    since = format_ts(T0 + timedelta(hours=7, minutes=22, seconds=5))  # inside a rollup bucket
    assert pg.events() == lite.events()
    for kw in ({"event_type": "weather.observation"}, {"prefix": "vision."}, {"prefix": "vision.", "limit": 9},
               {"since": since, "until": format_ts(T0 + timedelta(days=1))}, {"include_synthetic": False},
               {"exclude": ("sensor.", "node.")}, {"prefix": "weather", "limit": 3, "since": since}):
        assert pg.events(**kw) == lite.events(**kw), kw
    for since_ in (format_ts(T0), since, format_ts(T0 + timedelta(hours=1))):
        assert pg.rain_by_bucket(since_) == lite.rain_by_bucket(since_)
        assert pg.rain_observations(since_) == lite.rain_observations(since_)
        seen, want = (arrivals(core, parse_ts(since_), now, timezone.utc, None) for core in (pg, lite))
        assert (seen.daily, seen.skip) == (want.daily, want.skip)
        assert coverage_json(seen, timezone.utc) == coverage_json(want, timezone.utc)
    assert pg.vehicles_present(now) == lite.vehicles_present(now)
    assert pg.sensor_status(now) == lite.sensor_status(now)
    assert pg.node_status(now) == lite.node_status(now)
    assert pg.latest_ts() == lite.latest_ts()
    ps, ls = pg.storage_stats(), lite.storage_stats()
    assert ps["events_by_type"] == ls["events_by_type"] and ps["audit_records"] == ls["audit_records"]
    assert ps["database_bytes"] > 0
    assert rollup(pg) == rollup(lite) and pg.verify_rollups() and lite.verify_rollups()
    assert pg.audit_log() == lite.audit_log() and pg.verify_audit() and lite.verify_audit()


@NEEDS_PG
def test_the_same_events_give_the_same_answers(pg_dsn, sim):
    lite, pg, now = pair(pg_dsn, sim)
    assert rollup(pg), "the simulation has no weather: the rollup would be untested"
    for core in (lite, pg):
        cameras.update(core, now)
    assert arrivals(pg, T0, now, timezone.utc, None).coverage.times.watched and pg.vehicles_present(now) >= 0
    same_answers(lite, pg, now)
    # the second delivery of events is a duplicate on both, and changes nothing
    for core in (lite, pg):
        assert {core.ingest(b, now) for b in sim[1][:50]} == {"duplicate"}
    same_answers(lite, pg, now)
    pg.close()


@NEEDS_PG
def test_deletion_retention_and_the_rollup_stay_in_step(pg_dsn, sim):
    lite, pg, now = pair(pg_dsn, sim)
    a, b = format_ts(T0 + timedelta(hours=5, minutes=7)), format_ts(T0 + timedelta(hours=30))
    for core in (lite, pg):
        assert core.delete_events(now, "ann", since=a, until=b, prefix="weather") > 0
    same_answers(lite, pg, now)
    later = now + timedelta(days=40)
    assert pg.apply_retention(later) == lite.apply_retention(later) > 0
    same_answers(lite, pg, later)
    for core in (lite, pg):
        core.delete_events(later, "ann", since="2000-01-01T00:00:00Z", until="2100-01-01T00:00:00Z")
    assert rollup(pg) == [] and pg.verify_rollups()
    assert pg.events() == [] and pg.storage_stats()["events_by_type"] == {}
    pg.close()


@NEEDS_PG
def test_rain_flags_of_other_types_and_unreadable_bodies_count_like_sqlite(pg_dsn):
    lite, pg = CoreService(), CoreService(pg_dsn)
    for core in (lite, pg):
        for i, flag in enumerate([True, False, "absent"] * 3):
            meta = {"temp_c": 4} if flag == "absent" else {"temp_c": 4, "raining": flag}
            e = make_event(sensor_id="w", node_id="n", event_type="weather.observation", adapter="t", metadata=meta,
                           when=T0 + timedelta(minutes=7 * i), event_id=f"{i:032x}", synthetic=True)
            assert core.ingest(json.dumps(e.to_dict()), T0 + timedelta(hours=1)) == "accepted"
    assert pg.rain_observations(format_ts(T0)) == lite.rain_observations(format_ts(T0)) != []
    assert sum(r[1] for r in rollup(lite)) >= 2
    odd = [json.dumps({"metadata": {"raining": flag}}) for flag in (1, 0, 0.0, 2.5, "", "no", "0", [], None, {"a": 1})]
    for core in (lite, pg):
        # rows that bypass validation (a lab core, a script): the triggers must not fail on them
        for i, body in enumerate(["not json", "[1]", '{"metadata": 3}', *odd]):
            row = (f"x{i}", "2026-01-05T00:30:00.000000Z", "n", "w", "weather.observation", "normalized", None,
                   "standard", "operational", 1, "2026-01-05T01:00:00.000000Z", body)
            with core.db:
                core.db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row)
    assert rollup(pg) == rollup(lite) and pg.verify_rollups() and lite.verify_rollups()
    for core in (lite, pg):
        core.delete_events(T0, "ann", since="2000-01-01T00:00:00Z", until="2100-01-01T00:00:00Z")
    assert rollup(pg) == rollup(lite) == []
    pg.close()


@NEEDS_PG
def test_a_partial_delete_in_a_bucket_subtracts_the_rain_flags_like_sqlite(pg_dsn):
    lite, pg = CoreService(), CoreService(pg_dsn)
    flags = [True, True, False, True, False, True]  # one 15-minute bucket, one event every 2 minutes
    for core in (lite, pg):
        for i, flag in enumerate(flags):
            e = make_event(sensor_id="w", node_id="n", event_type="weather.observation", adapter="t",
                           metadata={"temp_c": 4, "raining": flag}, when=T0 + timedelta(minutes=2 * i),
                           event_id=f"{i:032x}", synthetic=True)
            assert core.ingest(json.dumps(e.to_dict()), T0 + timedelta(hours=1)) == "accepted"
    assert rollup(pg) == rollup(lite) == [("2026-01-05T00:00:00.000000Z", 6, 4)]
    now = T0 + timedelta(hours=1)
    for since, until, obs, rain in ((0, 3, 4, 2), (5, 7, 3, 1)):
        a, b = format_ts(T0 + timedelta(minutes=since)), format_ts(T0 + timedelta(minutes=until))
        for core in (lite, pg):
            assert core.delete_events(now, "ann", since=a, until=b) > 0
        assert rollup(pg) == rollup(lite) == [("2026-01-05T00:00:00.000000Z", obs, rain)]
        assert pg.verify_rollups() and lite.verify_rollups()
    pg.close()


@NEEDS_PG
def test_consent_withdrawal_commands_and_conflicts_match(pg_dsn):
    lite, pg = CoreService(), CoreService(pg_dsn)

    def presence(i, minute, **meta):
        return json.dumps(make_event(sensor_id="p", node_id="n", event_type="presence.enrolled_device", adapter="t",
                                     when=T0 + timedelta(minutes=minute), event_id=f"{i:031x}p", synthetic=True,
                                     metadata={"enrollment_ref": "phone", "present": True, **meta}).to_dict())

    def status(i, instance):
        return json.dumps(make_event(sensor_id="n-supervisor", node_id="n", event_type="node.status", adapter="t",
                                     when=T0 + timedelta(minutes=i), event_id=f"{i:031x}s", synthetic=True,
                                     metadata={"remote_settings": False, "commands_refused": 0, "instance": instance,
                                               "boot": 7, "seq": i}).to_dict())

    now = T0 + timedelta(hours=1)
    for core in (lite, pg):
        for i in range(3):
            assert core.ingest(presence(i, i), now) == "accepted"
        assert core.ingest(presence(9, 10, present=False, withdrawn=True), now) == "accepted"
        assert core.ingest(presence(3, 5), now) == "rejected"  # a late copy from before the withdrawal
        assert core.ingest(presence(9, 10, present=False, withdrawn=True), now) == "duplicate"
        for i, instance in enumerate((1, 2, 1, 2, 1)):
            assert core.ingest(status(i, instance), now) == "accepted"
        seq = core.queue_command("n", {"adapters": {"s1": {"enabled": False}}}, now, "ann")
        assert core.due_commands(now) and core.due_commands(now + timedelta(days=2)) == []
        assert core.queue_command("n", {"adapters": {"s1": {"enabled": True}}}, now, "ann") > 0
        core.mark_published("n", seq, now)
        core.fail_command("n", seq, "invalid_setting", now)
    assert [e["metadata"].get("withdrawn") for e in pg.events("presence.enrolled_device")] == [True]
    assert pg.node_conflict("n", now) and pg.node_conflict("n", now) == lite.node_conflict("n", now)
    assert pg.node_status(now) == lite.node_status(now)
    assert pg.commands() == lite.commands()
    assert pg.audit_log() == lite.audit_log() and pg.verify_audit()
    assert [r[1] for r in pg.audit_log()].count("presence.withdrawn") == 1
    same = "SELECT node_id, ref, ts FROM presence_withdrawals"
    assert pg.db.execute(same).fetchall() == lite.db.execute(same).fetchall() != []
    pg.set_retention({"short": 5}, now, "ann")
    assert pg.retention.days["short"] == 5
    pg.close()


@NEEDS_PG
def test_the_audit_chain_does_not_fork_under_concurrent_writers(pg_dsn):
    cores = [CoreService(pg_dsn) for _ in range(4)]
    errors = []

    def write(core, n):
        try:
            for i in range(25):
                core.audit(T0 + timedelta(seconds=i), "t.test", {"writer": n, "i": i})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(c, n)) for n, c in enumerate(cores)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and len(cores[0].audit_log()) == 100 and cores[0].verify_audit()
    [c.close() for c in cores]


@NEEDS_PG
def test_two_cores_opening_one_database_and_a_lost_connection(pg_dsn, sim):
    psycopg = pytest.importorskip("psycopg")
    a, b = CoreService(pg_dsn), CoreService(pg_dsn, backfill=False)  # the API's way: no backfill
    assert a.verify_rollups() and b.verify_rollups()
    now = sim[0].end
    assert a.ingest(sim[1][0], now) == "accepted" and b.ingest(sim[1][0], now) == "duplicate"
    with psycopg.connect(pg_dsn, autocommit=True) as other:  # the server drops core's connection
        other.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid() "
                      "AND datname = current_database()")
    # transient: the event is not acknowledged (and not recorded as rejected), so the sender keeps it
    with pytest.raises(a.storage.transient_errors):
        a.ingest(sim[1][1], now)
    assert a.counters["rejected"] == 0
    assert a.ingest(sim[1][1], now) == "accepted"  # the next statement outside a transaction has a new connection
    a.close()
    b.close()


@pytest.mark.parametrize("dsn", ["postgresql://u:hunter2secret@[::1",
                                 "postgresql://u:hunter2secret@127.0.0.1:1/db?options=-c%20x=1=2"])
def test_an_address_that_cannot_be_used_is_not_echoed(dsn):
    """No server needed: libpq quotes a malformed address whole, and with it the password."""
    pytest.importorskip("psycopg")
    from signalweave_core.storage_pg import PgConnection
    with pytest.raises(Exception) as caught:  # noqa: PT011 - ValueError, or OperationalError for a refused port
        PgConnection(dsn)
    err = caught.value
    while err is not None:
        assert "hunter2secret" not in str(err) and "[::1" not in str(err)
        err = err.__cause__ or (None if err.__suppress_context__ else err.__context__)  # as a traceback shows


@NEEDS_PG
def test_columns_match_the_sqlite_schema(pg_dsn):
    lite, pg = CoreService(), CoreService(pg_dsn)
    for table in ("events", "audit", "settings", "node_commands", "presence_withdrawals", "rollup_weather"):
        cols = [r[1] for r in lite.db.execute(f"PRAGMA table_info({table})")]
        got = [r[0] for r in pg.db.execute("SELECT column_name FROM information_schema.columns WHERE "
                                           "table_schema='public' AND table_name=? ORDER BY ordinal_position",
                                           (table,))]
        assert got[:len(cols)] == cols, table  # PostgreSQL's events has one more: the arrival number, `rowid`
    pg.close()


@NEEDS_PG
def test_the_list_of_cameras_and_the_records_of_their_setup_are_alike(pg_dsn, sim):
    lite, pg, now = pair(pg_dsn, sim)
    for core in (lite, pg):
        cameras.update(core, now)
        old = cameras.load(core)["cameras"][0]
        cameras.remove(core, old["node"], old["sensor"], None, now + timedelta(days=1), "ann")
        cameras.update(core, now + timedelta(days=1))
    assert cameras.load(pg) == cameras.load(lite) and cameras.load(pg)["cameras"]
    assert pg.audit_log() == lite.audit_log() and pg.verify_audit()
