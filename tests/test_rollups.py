"""Stored rain rollups (ADR-0015): deleted with the events they come from, and the same answers."""
import json
import random
import signal
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from signalweave_analytics import (
    arrivals_by_day,
    dwell_durations,
    incomplete_days,
    local_time,
    rain_by_day,
    weather_effect,
    weather_effect_by_day,
)
from signalweave_core import CoreService
from signalweave_core.service import SCHEMA
from signalweave_events import format_ts, make_event, parse_ts

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)


def doc(event_type, metadata, when, sensor="s", **kw):
    return make_event(sensor_id=sensor, node_id="n", event_type=event_type, when=when, adapter="t",
                      metadata=metadata, **kw).to_dict()


def weather(when, raining=None, **kw):
    flag = {} if raining is None else {"raining": raining}
    return doc("weather.observation", {"temp_c": 5, **flag}, when, **kw)


def put(core, event, now):
    assert core.ingest(json.dumps(event), now) == "accepted"


def stored(core):
    return core.db.execute("SELECT bucket, observations, raining FROM rollup_weather ORDER BY bucket").fetchall()


def expected(core):
    """The rollup worked out here from the stored events, without the SQL under test."""
    totals: dict[str, list[int]] = {}
    for e in core.events("weather.observation"):
        if e["metadata"].get("raining") is None:
            continue
        t = parse_ts(e["timestamp"])
        start = t.replace(minute=t.minute - t.minute % 15, second=0, microsecond=0)
        total = totals.setdefault(start.strftime("%Y-%m-%dT%H:%M:%S.000000Z"), [0, 0])
        total[0] += 1
        total[1] += e["metadata"]["raining"]
    return [(k, *v) for k, v in sorted(totals.items())]


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_no_ingest_or_delete_leaves_the_rollup_out_of_step_with_the_events(seed):
    rng = random.Random(seed)
    core = CoreService()
    core.throwaway_data()
    now, sent, buckets_seen, done = T0, [], 0, set()
    categories = ("ephemeral", "short", "standard", "long", "audit")

    def new_event():
        # mostly recent and close together, so that buckets hold several; some late by days
        age = rng.uniform(-1800, 3600) if rng.random() < 0.8 else rng.uniform(0, 6 * 86400)
        when = now - timedelta(seconds=age)
        kind = rng.choice(["rain", "rain", "rain", "no-flag", "vision", "health"])
        retention = {"retention_category": rng.choice(categories)}
        if kind == "rain":
            return weather(when, rng.random() < 0.5, **retention)
        if kind == "no-flag":
            return weather(when, **retention)
        if kind == "vision":
            return doc("vision.vehicle.entered", {"track_id": "t1"}, when, **retention)
        return doc("sensor.health", {"state": "ok"}, when, **retention)

    for _ in range(400):
        op = rng.choices(["ingest", "duplicate", "retention", "delete", "raw"], [70, 10, 6, 8, 6])[0]
        if op == "ingest":
            for _ in range(rng.randrange(1, 6)):
                sent.append(json.dumps(new_event()))
                assert core.ingest(sent[-1], now) == "accepted"
        elif op == "duplicate" and sent:  # either still stored, or deleted since and offered again
            assert core.ingest(rng.choice(sent[-40:]), now) in ("accepted", "duplicate")
        elif op == "retention":
            now += timedelta(hours=rng.choice([1, 6, 24, 72, 24 * 30]))
            if core.apply_retention(now):
                done.add("retention")
        elif op == "delete":
            start = now - timedelta(seconds=rng.uniform(0, 2 * 86400))
            prefix = rng.choice(["", "weather.", "weather.observation", "vision."])
            if core.delete_events(now, "test", since=format_ts(start), prefix=prefix,
                                  until=format_ts(start + timedelta(seconds=rng.uniform(60, 86400)))):
                done.add(prefix)
        elif op == "raw":
            ids = [r[0] for r in core.db.execute("SELECT event_id FROM events ORDER BY ts, event_id")]
            with core.db:
                for event_id in rng.sample(ids, min(len(ids), rng.randrange(1, 4))):
                    core.db.execute("DELETE FROM events WHERE event_id=?", (event_id,))
        assert core.verify_rollups()
        assert stored(core) == expected(core)
        buckets_seen = max(buckets_seen, len(stored(core)))
    assert buckets_seen > 5 and done == {"retention", "", "weather.", "weather.observation", "vision."}
    with core.db:
        core.db.execute("DELETE FROM events")
    assert stored(core) == [] and core.verify_rollups()


def test_the_rollup_holds_only_time_and_counts():
    core = CoreService()
    if core.storage.name == "sqlite":
        columns = [r[1] for r in core.db.execute("PRAGMA table_info(rollup_weather)")]
    else:
        columns = [r[0] for r in core.db.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name='rollup_weather' "
            "AND table_schema=current_schema() ORDER BY ordinal_position")]
    assert columns == ["bucket", "observations", "raining"]


def test_verify_rollups_notices_a_total_that_does_not_match():
    core = CoreService()
    put(core, weather(T0, True), T0)
    assert core.verify_rollups()
    core.db.execute("UPDATE rollup_weather SET raining=0")
    assert not core.verify_rollups()


def test_deleting_a_day_through_the_api_removes_its_buckets(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    db, auth, password = str(tmp_path / "core.db"), str(tmp_path / "auth.db"), "correct horse battery"
    core = CoreService(db)
    for day in range(3):
        for minute in (0, 5, 20):
            put(core, weather(T0 + timedelta(days=day, hours=10, minutes=minute), minute == 0), T0 + timedelta(days=3))
    assert len(stored(core)) == 6
    AuthStore(auth).set_user("admin", password, "admin")
    client = TestClient(create_app(db, auth, secure_cookie=False), base_url="http://localhost")
    headers = {"x-signalweave": "1"}
    client.post("/api/login", json={"username": "admin", "password": password}, headers=headers).raise_for_status()
    since, until = format_ts(T0 + timedelta(days=1)), format_ts(T0 + timedelta(days=2))
    answer = client.post("/api/delete", json={"since": since, "until": until, "confirm": "delete"}, headers=headers)
    assert answer.json() == {"removed": 3}
    assert [b[:10] for b, _, _ in stored(core)] == ["2026-01-05"] * 2 + ["2026-01-07"] * 2
    assert core.verify_rollups() and core.verify_audit()
    record = [detail for _, kind, detail in core.audit_log() if kind == "data.deleted"]
    assert record == [{"by": "admin", "since": since, "until": until, "prefix": False, "removed": 3,
                       "zone_reports": None}]


def per_day(events, tz):
    totals: dict[str, tuple[int, int]] = {}
    for e in events:
        if e["metadata"].get("raining") is not None:
            day = local_time(e, tz).date().isoformat()
            seen, wet = totals.get(day, (0, 0))
            totals[day] = seen + 1, wet + e["metadata"]["raining"]
    return totals


@pytest.mark.parametrize("zone,start", [
    ("UTC", datetime(2026, 3, 5, tzinfo=timezone.utc)),
    ("America/New_York", datetime(2026, 3, 5, tzinfo=timezone.utc)),  # clocks go forward on 8 March
    ("America/New_York", datetime(2026, 10, 29, tzinfo=timezone.utc)),  # and back on 1 November
    ("Asia/Kathmandu", datetime(2026, 3, 5, tzinfo=timezone.utc)),  # +5:45
    ("Australia/Lord_Howe", datetime(2026, 4, 2, tzinfo=timezone.utc)),  # a half-hour change on 5 April
    ("Australia/Lord_Howe", datetime(2026, 10, 1, tzinfo=timezone.utc)),
])
def test_weather_from_buckets_is_the_weather_from_the_observations(zone, start):
    tz, rng = ZoneInfo(zone), random.Random(zone)
    core = CoreService()
    core.throwaway_data()
    end = start + timedelta(days=7)
    for day in range(7):
        for quarter in range(96):
            when = start + timedelta(days=day, minutes=15 * quarter, seconds=rng.choice([0, rng.uniform(0, 899)]))
            wet_day = when.astimezone(tz).date().toordinal() % 2 == 0  # so that both kinds of local day exist
            put(core, weather(when, None if rng.random() < 0.05 else rng.random() < (0.6 if wet_day else 0.05)), end)
    daily = {(start + timedelta(days=d)).date().isoformat(): 10 + d for d in range(-1, 9)}
    boundary = start + timedelta(days=1, hours=9, minutes=15)
    # on a boundary, inside a bucket either side of its observation, and before all data
    offsets = (0, 1e-6, 450, 899.999999, -1)
    for since in [start - timedelta(days=1), *(boundary + timedelta(seconds=s) for s in offsets)]:
        events = core.events("weather.observation", since=format_ts(since))
        rain = rain_by_day(core.rain_by_bucket(format_ts(since)), tz)
        assert rain == per_day(events, tz)
        assert weather_effect_by_day(daily, rain) == weather_effect(daily, events, tz)
    assert weather_effect_by_day(daily, rain)["enough_data"]


def test_the_part_of_the_first_bucket_after_since_is_counted_from_the_events():
    core = CoreService()
    for minute, raining in ((1, True), (6, False), (14, True), (20, True)):
        put(core, weather(T0 + timedelta(minutes=minute), raining), T0 + timedelta(hours=1))
    first, second = "2026-01-05T00:00:00.000000Z", "2026-01-05T00:15:00.000000Z"
    assert core.rain_by_bucket(format_ts(T0)) == [(first, 3, 2), (second, 1, 1)]
    assert core.rain_by_bucket(format_ts(T0 + timedelta(minutes=6))) == [(first, 2, 1), (second, 1, 1)]
    assert core.rain_by_bucket(format_ts(T0 + timedelta(minutes=14, seconds=1))) == [(second, 1, 1)]


def test_an_offset_that_does_not_line_up_with_the_buckets_is_refused():
    buckets = [("2026-01-05T23:45:00.000000Z", 2, 1)]
    assert rain_by_day(buckets, timezone(timedelta(minutes=15))) == {"2026-01-06": (2, 1)}
    assert rain_by_day(buckets, timezone(timedelta(minutes=7))) is None


@pytest.mark.parametrize("zone", ["UTC", "America/New_York", "Asia/Kathmandu", "Australia/Lord_Howe", "Test/Seven"])
def test_summary_weather_agrees_with_the_observations(tmp_path, monkeypatch, zone):
    """Through the route, including the fallback: "Test/Seven" stands for a fixed +00:07 offset."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api import app as api
    from signalweave_api.auth import AuthStore

    seven = timezone(timedelta(minutes=7))
    monkeypatch.setattr(api, "ZoneInfo", lambda name: seven if name == "Test/Seven" else ZoneInfo(name))
    fallbacks = []
    observations = CoreService.rain_observations
    monkeypatch.setattr(
        CoreService, "rain_observations",
        lambda self, since, synthetic=None: fallbacks.append(since) or observations(self, since, synthetic))
    db, auth, password = str(tmp_path / "core.db"), str(tmp_path / "auth.db"), "correct horse battery"
    core = CoreService(db)
    core.throwaway_data()
    now = datetime.now(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=9)
    for hour in range(8 * 24):
        when = start + timedelta(hours=hour, minutes=hour % 60)
        put(core, weather(when, (hour // 24) % 2 == 0 and hour % 3 == 0), now)
        if hour % 5 == 0:
            put(core, doc("vision.vehicle.entered", {"track_id": f"t{hour}"}, when, sensor="a-cam"), now)
    AuthStore(auth).set_user("viewer", password, "viewer")
    client = TestClient(api.create_app(db, auth, secure_cookie=False), base_url="http://localhost")
    client.post("/api/login", json={"username": "viewer", "password": password},
                headers={"x-signalweave": "1"}).raise_for_status()
    summary = client.get("/api/summary", params={"days": 35, "tz": zone}).json()
    tz = seven if zone == "Test/Seven" else ZoneInfo(zone)
    assert summary["weather"] == weather_effect(
        summary["arrivals_by_day"], core.events("weather.observation", since=format_ts(now - timedelta(days=35))),
        tz, skip=set(summary["incomplete_days"]))
    assert summary["weather"]["wet"]["days"] and summary["weather"]["dry"]["days"]
    assert bool(fallbacks) == (zone == "Test/Seven")


def test_a_prefix_query_returns_the_same_events_with_and_without_the_index_range():
    core = CoreService()
    for n, kind in enumerate(["vision.person.detected", "vision.vehicle.entered", "weather.observation"]):
        metadata = {"temp_c": 1} if kind.startswith("weather") else {"track_id": "t1"}
        put(core, doc(kind, metadata, T0 + timedelta(seconds=n)), T0 + timedelta(hours=1))
    for prefix in ("vision.", "vision.vehicle.", "w", "vision.person.detected", "nothing.",
                   "vision\U0010ffff", "vision\ud7ff"):
        wanted = [e for e in core.events() if e["event_type"].startswith(prefix)]
        assert core.events(prefix=prefix) == wanted == core.events(prefix=prefix, limit=100)


def test_slim_camera_health_gives_the_analytics_the_same_answers():
    core = CoreService()
    now = T0 + timedelta(days=4)
    for hour in range(72):
        if 30 < hour < 34:  # a gap in the heartbeats
            continue
        state = "failed" if hour == 50 else "ok"
        for sensor in ("a-cam", "b-cam", "a-gps"):
            put(core, doc("sensor.health", {"state": state}, T0 + timedelta(hours=hour), sensor=sensor), now)
    since = format_ts(T0)
    full, slim = core.camera_health(since), core.camera_health_brief(since)
    assert len(slim) == len(full) > 100
    for tz in (timezone.utc, ZoneInfo("Asia/Kathmandu")):
        assert incomplete_days(slim, tz, now=now) == incomplete_days(full, tz, now=now)
        assert arrivals_by_day(slim, tz) == arrivals_by_day(full, tz)
    assert dwell_durations(slim) == dwell_durations(full) == []


@pytest.mark.sqlite_only("builds an old SQLite file by hand; PostgreSQL has no pre-rollup database to open")
def test_a_database_from_before_the_rollup_is_filled_in_once(tmp_path):
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    events = [weather(T0 + timedelta(minutes=m), m % 2 == 0) for m in range(0, 120, 7)] + [weather(T0)]
    for n, e in enumerate(events):
        old.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"event-{n:04d}", e["timestamp"].rstrip("Z") + ".000000Z", "n", "s", "weather.observation",
                     "normalized", None, "standard", "public", 1, e["timestamp"], json.dumps(e)))
    old.commit()
    old.close()
    core = CoreService(path)
    assert core.verify_rollups() and sum(n for _, n, _ in stored(core)) == len(events) - 1
    filled = stored(core)
    core.close()
    core = CoreService(path)
    assert stored(core) == filled and core.verify_rollups()
    put(core, weather(T0, True), T0 + timedelta(days=1))
    assert core.verify_rollups() and stored(core) != filled


def test_the_api_neither_backfills_nor_waits_and_answers_from_the_observations(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    db, auth, password = str(tmp_path / "core.db"), str(tmp_path / "auth.db"), "correct horse battery"
    core = CoreService(db)
    now = datetime.now(timezone.utc)
    start = now.replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=9)
    for day in range(8):
        put(core, weather(start + timedelta(days=day), day % 2 == 0), now)
        put(core, doc("vision.vehicle.entered", {"track_id": f"t{day}"}, start + timedelta(days=day), sensor="a-cam"),
            now)
    AuthStore(auth).set_user("viewer", password, "viewer")
    client = TestClient(create_app(db, auth, secure_cookie=False), base_url="http://localhost")
    client.post("/api/login", json={"username": "viewer", "password": password},
                headers={"x-signalweave": "1"}).raise_for_status()
    from_rollup = client.get("/api/summary").json()["weather"]
    assert from_rollup["wet"]["days"] == 4 and from_rollup["dry"]["days"] == 4
    with core.db:  # as an older database: no totals, no marker
        core.db.execute("DELETE FROM rollup_weather")
        core.db.execute("DELETE FROM settings WHERE key='rollup_weather'")

    core.storage.begin_write("backfill")  # someone else holds the write lock, as a backfilling core does
    began = time.monotonic()
    reader = CoreService(db, backfill=False)
    assert reader.rain_by_bucket(format_ts(start)) is None
    reader.close()
    assert client.get("/api/summary").json()["weather"] == from_rollup
    assert time.monotonic() - began < 5  # waiting for the lock would take 10 s and then fail
    core.db.rollback()

    create_app(db, auth, secure_cookie=False)  # an API start does not fill it in either
    assert stored(core) == [] and not core.verify_rollups()
    CoreService(db).close()  # core does
    assert core.verify_rollups() and stored(core)
    assert client.get("/api/summary").json()["weather"] == from_rollup


def test_an_empty_rain_flag_counts_as_not_raining():
    core = CoreService(profile="lab")  # only a lab may store a flag that is not a boolean
    put(core, weather(T0, "", synthetic=True), T0)  # the lab exemption is for synthetic data
    assert stored(core) == [("2026-01-05T00:00:00.000000Z", 1, 0)] and core.verify_rollups()
    assert core.rain_by_bucket(format_ts(T0 + timedelta(seconds=-1))) == stored(core)
    assert [e["metadata"]["raining"] for e in core.rain_observations(format_ts(T0))] == [False]
    put(core, weather(T0, True), T0)
    with core.db:
        core.db.execute(f"DELETE FROM events WHERE {core.storage.jtext('body', 'metadata.raining')}=''")
    assert stored(core) == [("2026-01-05T00:00:00.000000Z", 1, 1)] and core.verify_rollups()


def test_a_body_that_is_not_json_cannot_block_a_delete_or_the_backfill(tmp_path):
    """Nothing writes one, but a failing trigger would stop retention."""
    path = str(tmp_path / "core.db")
    core = CoreService(path)
    with core.db:
        core.db.execute("INSERT INTO events VALUES ('event-bad','2026-01-05T00:00:00.000000Z','n','s',"
                        "'weather.observation','normalized',NULL,'standard','public',1,'','not json')")
        core.db.execute("DELETE FROM settings WHERE key='rollup_weather'")
    core.close()
    core = CoreService(path)
    assert stored(core) == [] and core.verify_rollups()
    assert core.apply_retention(T0 + timedelta(days=200)) == 1


def run_core_loop(tmp_path, monkeypatch, sweeps, turns):
    """The real main loop with a stand-in broker client, for `turns` turns. `sweeps` says which retention
    sweeps fail (True), each half way through a delete. Returns what each turn and sweep saw."""
    mqtt = pytest.importorskip("paho.mqtt.client")
    from signalweave_core import mqtt_ingest

    seen = {"in_transaction": [], "sweeps": 0, "core": None}
    real = CoreService.apply_retention

    def apply_retention(core, now):
        seen["core"] = core
        seen["sweeps"] += 1
        if seen["sweeps"] <= len(sweeps) and sweeps[seen["sweeps"] - 1]:
            core.db.execute("DELETE FROM events")  # leaves a transaction open, holding the write lock
            raise sqlite3.OperationalError("database is locked")
        return real(core, now)

    class Client:
        def __init__(self, *a, **kw):
            pass

        def __getattr__(self, name):
            return lambda *a, **kw: None

        def is_connected(self):
            return False

        def loop(self, timeout):
            seen["in_transaction"].append(seen["core"].db.in_transaction)
            if len(seen["in_transaction"]) == turns:
                signal.raise_signal(signal.SIGTERM)
            return mqtt.MQTT_ERR_SUCCESS

    monkeypatch.setattr(mqtt, "Client", Client)
    monkeypatch.setattr(CoreService, "apply_retention", apply_retention)
    monkeypatch.setattr(mqtt_ingest, "READY_FILE", tmp_path / "ready")
    monkeypatch.setenv("SW_DB_PATH", str(tmp_path / "core.db"))
    previous = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.raises(SystemExit if turns else sqlite3.OperationalError):
            mqtt_ingest.main()
    finally:
        signal.signal(signal.SIGTERM, previous)
    return seen


def test_core_stays_up_when_the_retention_sweep_raises(tmp_path, monkeypatch, caplog):
    seen = run_core_loop(tmp_path, monkeypatch, [True], 3)
    assert seen["in_transaction"] == [False] * 3
    assert seen["sweeps"] == 1  # not retried on every turn of the loop
    assert "retention sweep failed" in caplog.text


def test_a_success_resets_the_count_of_failed_sweeps(tmp_path, monkeypatch):
    from signalweave_core import mqtt_ingest

    monkeypatch.setattr(mqtt_ingest, "SWEEP_RETRY_S", 0)
    monkeypatch.setattr(mqtt_ingest, "SWEEP_EVERY_S", 0)
    seen = run_core_loop(tmp_path, monkeypatch, [True] * 4 + [False] + [True] * 4, 10)
    assert seen["sweeps"] == 10 and seen["in_transaction"] == [False] * 10


def test_five_failed_sweeps_in_a_row_end_core(tmp_path, monkeypatch):
    from signalweave_core import mqtt_ingest

    monkeypatch.setattr(mqtt_ingest, "SWEEP_RETRY_S", 0)
    seen = run_core_loop(tmp_path, monkeypatch, [True] * 5, 0)  # no stop signal: it must raise by itself
    assert seen["sweeps"] == 5 and len(seen["in_transaction"]) == 4
    assert not seen["core"].db.in_transaction
