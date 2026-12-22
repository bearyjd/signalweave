"""Analytics added for the brief (weekly, weather, zones, presence), plus audit pruning and rate limits."""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_analytics import weather_effect, weekly, zone_counts
from signalweave_core import CoreService
from signalweave_events import make_event

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)  # a Monday


def doc(event_type, metadata, when=T0, **kw):
    return make_event(sensor_id="s", node_id="n", event_type=event_type, when=when, adapter="t",
                      metadata=metadata, **kw).to_dict()


def rain(day, wet):
    return doc("weather.observation", {"temp_c": 5, "raining": wet}, T0 + timedelta(days=day, hours=12))


def test_weekly_totals_follow_iso_weeks():
    assert weekly({"2026-01-04": 1, "2026-01-05": 2, "2026-01-11": 3, "2026-01-12": 4}) == {
        "2026-W01": 1, "2026-W02": 5, "2026-W03": 4}


def test_weather_effect_needs_enough_days_and_skips_unreliable_ones():
    days = [(T0 + timedelta(days=i)).date().isoformat() for i in range(8)]
    daily = dict(zip(days, [2, 2, 2, 10, 10, 10, 99, 99], strict=True))
    obs = [rain(i, i < 3) for i in range(7)]  # day 7 has no observation
    out = weather_effect(daily, obs, skip={days[6]})
    assert out == {"wet": {"days": 3, "median": 2}, "dry": {"days": 3, "median": 10}, "enough_data": True}
    assert weather_effect(daily, obs[:4])["enough_data"] is False


def test_zone_visits_count_each_track_once_per_zone():
    evs = [doc("vision.vehicle.entered", {"track_id": t}, zone=z)
           for t, z in (("a", "street"), ("a", "driveway"), ("a", "street"), ("b", "street"))]
    assert zone_counts(evs) == {"street": 2, "driveway": 1}


def test_old_audit_records_are_pruned_and_the_chain_still_verifies():
    core = CoreService()
    for day in (0, 1, 400):
        core.audit(T0 + timedelta(days=day), "test", {"day": day})
    core.apply_retention(T0 + timedelta(days=401))
    assert [d.get("day") for _, k, d in core.audit_log() if k == "test"] == [400]
    assert core.verify_audit()
    core.apply_retention(T0 + timedelta(days=2000))  # everything expires, including the last record
    core.audit(T0 + timedelta(days=2001), "test", {})
    assert core.verify_audit()
    core.db.execute("UPDATE audit SET detail='{}' WHERE id=(SELECT MIN(id) FROM audit)")
    assert not core.verify_audit()


def test_a_flooding_node_is_throttled_without_losing_data_or_affecting_others():
    core = CoreService(node_rate=1, node_burst=3)

    def send(node, i, now):
        d = {**doc("weather.observation", {"temp_c": 1}), "node_id": node}
        d["event_id"] = f"event-{node}-{i:04d}"
        return core.ingest(json.dumps(d), now, source_node=node)

    assert [send("a", i, T0) for i in range(5)] == ["accepted"] * 3 + ["deferred"] * 2
    assert send("b", 0, T0) == "accepted"
    assert send("a", 3, T0 + timedelta(seconds=2)) == "accepted"  # offered again later
    assert [k for _, k, _ in core.audit_log()] == ["defer.rate_limit"]  # noted once, not per message


def test_viewers_cannot_see_who_is_home(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    db, auth = str(tmp_path / "c.db"), str(tmp_path / "a.db")
    store, pw = AuthStore(auth), "a long enough password"
    for role in ("viewer", "operator"):
        store.set_user(role, pw, role)
    now = datetime.now(timezone.utc)
    core = CoreService(db)
    for ref, extra in (("phone", {}), ("old-tablet", {"withdrawn": True})):
        core.ingest(json.dumps(doc("presence.enrolled_device",
                                   {"enrollment_ref": ref, "present": not extra, **extra}, now)), now)
    core.close()
    app = create_app(db, auth, secure_cookie=False, db_warn_bytes=1)

    def client(role):
        c = TestClient(app, base_url="http://localhost")
        c.post("/api/login", json={"username": role, "password": pw}, headers={"x-signalweave": "1"})
        return c

    viewer, operator = client("viewer"), client("operator")
    assert viewer.get("/api/presence").status_code == 403
    assert viewer.get("/api/events?prefix=presence.").json() == []
    assert [p["ref"] for p in operator.get("/api/presence").json()] == ["phone"]
    assert len(operator.get("/api/events?prefix=presence.").json()) == 2
    storage = operator.get("/api/storage").json()
    assert storage["database_bytes"] > storage["warn_bytes"] == 1
    assert storage["version"] == "unknown"  # not built as an image
    assert {"arrivals_by_week", "weather", "zones"} <= viewer.get("/api/summary").json().keys()


def test_simulated_radio_produces_waterfall_rows():
    from signalweave_adapter_sdr import SimSdr

    events = [e for e in SimSdr("sdr", "n", {"seed": 1}).poll(T0) if e.event_type == "rf.spectrum"]
    assert {e.metadata["band"] for e in events} == {"wifi_2g4", "ism_433"}
    assert all(len(e.metadata["bins_dbm"]) == 64 and CoreService().ingest(json.dumps(e.to_dict()), T0) == "accepted"
               for e in events)


def _described(adapter, times=(0,), start=T0, **policy):
    from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool

    t = MemoryTransport()
    node = EdgeNode("n", [adapter], PrivacyFilter(PrivacyPolicy(**policy), "n"), Spool(), t, heartbeat_s=0)
    node.start()
    for s in times:
        node.tick(start + timedelta(seconds=s))
    return [json.loads(p) for _, p in t.log]


def test_a_camera_describes_itself_and_its_zones_once_an_hour_but_never_its_masks():
    from signalweave_adapter_vision import SimVision

    sent = _described(SimVision("cam", "n", {"seed": 1}), times=(0, 60, 3600), masked_zones=["walkway"])
    kinds = [e["event_type"] for e in sent if e["event_type"] in ("sensor.adapter", "sensor.zones")]
    assert kinds == ["sensor.adapter", "sensor.zones"] * 2  # at the start and an hour later
    adapter = next(e for e in sent if e["event_type"] == "sensor.adapter")["metadata"]
    assert adapter["synthetic"] is True and adapter["requires_hardware"] is False
    assert {e["zone"] for e in sent if e["event_type"] == "sensor.zones"} == {"driveway"}  # walkway is masked
    assert all(CoreService().ingest(json.dumps(e), T0) == "accepted" for e in sent)


def _kinds_flags(adapter):
    sent = _described(adapter)
    meta = next(e for e in sent if e["event_type"] == "sensor.adapter")["metadata"]
    assert all(CoreService().ingest(json.dumps(e), T0) == "accepted" for e in sent)
    return meta["vision_events"], meta["vehicle_events"]


def test_the_sensor_description_says_whether_it_sees_images_and_vehicles():
    from signalweave_adapter_env import SimWeather
    from signalweave_adapter_vision import SimVision
    from signalweave_sdk import Capabilities, SensorAdapter

    class MotionOnly(SensorAdapter):
        synthetic = True

        def capabilities(self):
            return Capabilities(("vision.motion",), timestamp_precision_ms=200.0)

        def poll(self, now):
            return []

    assert _kinds_flags(SimVision("cam", "n", {"seed": 1})) == (True, True)
    assert _kinds_flags(MotionOnly("m", "n")) == (True, False)  # a motion-only camera never sees vehicles
    assert _kinds_flags(SimWeather("wx", "n", {"seed": 1})) == (False, False)


def test_zones_masked_by_a_restart_are_gone_from_core_at_once():
    """Within the hour in which the camera already described itself, and also if the mask is then taken off again."""
    from signalweave_adapter_vision import SimVision
    from signalweave_core.alertrules import AlertRules
    from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool

    class Two(SimVision):
        def describe_zones(self):
            return [("gate", [0, 0, 1, 0, 1, 1]), ("yard", [0, 0, 1, 0, 1, 1])]
    core = CoreService()
    for minute, masked, left in ((0, (), {"gate", "yard"}), (5, ("yard",), {"gate"}), (10, (), {"gate", "yard"}),
                                 (15, ("yard",), {"gate"}), (20, ("gate", "yard"), set())):
        t, now = MemoryTransport(), T0 + timedelta(minutes=minute)
        node = EdgeNode("n", [Two("cam", "n", {"seed": 1})], PrivacyFilter(PrivacyPolicy(masked_zones=masked), "n"),
                        Spool(), t, heartbeat_s=0)
        node.start()
        node.tick(now)
        for _, payload in t.log:
            core.ingest(payload, now)
        assert AlertRules(core).zones_in_use(now) == {("n", zone) for zone in left}, minute
    core.close()


def test_a_sensor_that_cannot_describe_itself_still_polls(caplog):
    from signalweave_sdk import SensorAdapter

    class Mute(SensorAdapter):
        def capabilities(self):
            raise NotImplementedError

        def poll(self, now):
            return []

    caplog.set_level("DEBUG", logger="signalweave.edge")
    assert _described(Mute("m", "n", {}), times=(0, 10)) == []
    said = [r.getMessage() for r in caplog.records if "describe itself" in r.getMessage()]
    assert said == ["sensor m cannot describe itself yet: NotImplementedError"]  # once, not every tick


def test_a_sensor_that_is_not_ready_on_the_first_tick_is_described_on_a_later_one():
    from signalweave_sdk import Capabilities, SensorAdapter

    class Late(SensorAdapter):  # like an isolated plugin whose process has not answered yet
        polls = 0

        def capabilities(self):
            if not self.polls:
                raise RuntimeError("the plugin has not started yet")
            return Capabilities(("weather.observation",), 1.0)

        def poll(self, now):
            self.polls += 1
            return []

    sent = _described(Late("late", "n", {}), times=(0, 1, 2))
    assert [e["event_type"] for e in sent] == ["sensor.adapter"]  # once, and well within the first hour


def test_descriptions_do_not_keep_a_dead_sensor_looking_alive():
    now = datetime.now(timezone.utc)
    core = CoreService()
    # stale: by when core heard the sensor (receipt), not the node's own stamp (test_time_cross_feature.py)
    health = doc("sensor.health", {"state": "ok", "poll_ms": 3.5}, now - timedelta(hours=2))
    assert core.ingest(json.dumps(health), now - timedelta(hours=2)) == "accepted"
    adapter = doc("sensor.adapter", {"adapter": "x", "version": "1.0", "synthetic": True, "requires_hardware": False,
                                     "timestamp_precision_ms": 1}, now)
    assert core.ingest(json.dumps(adapter), now) == "accepted"
    status = core.sensor_status(now)
    assert [s["stale"] for s in status.values()] == [True] and next(iter(status.values()))["poll_ms"] == 3.5


def test_adapters_and_zones_are_for_operators(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_adapter_vision import SimVision
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    db, auth, pw = str(tmp_path / "c.db"), str(tmp_path / "a.db"), "a long enough password"
    store = AuthStore(auth)
    for role in ("viewer", "operator"):
        store.set_user(role, pw, role)
    core, now = CoreService(db), datetime.now(timezone.utc)
    for e in _described(SimVision("cam", "n", {"seed": 1}), times=(0,), start=now):
        core.ingest(json.dumps(e), now)
    core.close()
    app = create_app(db, auth, secure_cookie=False)

    def client(role):
        c = TestClient(app, base_url="http://localhost")
        c.post("/api/login", json={"username": role, "password": pw}, headers={"x-signalweave": "1"})
        return c

    assert client("viewer").get("/api/zones").status_code == 403
    assert client("viewer").get("/api/adapters").status_code == 403
    op = client("operator")
    zones = {z["zone"]: z["polygon"] for z in op.get("/api/zones").json()}
    assert zones["driveway"] == [[0, 0.5], [1, 0.5], [1, 1], [0, 1]]
    assert [a["sensor_id"] for a in op.get("/api/adapters").json()] == ["cam"]


def test_review_fixes_for_zones_retention_and_limits(tmp_path):
    now = datetime.now(timezone.utc)
    core = CoreService()
    bad = doc("sensor.zones", {"polygon": [0, 0]}, now)
    nameless = {**doc("sensor.zones", {"polygon": [0, 0, 1, 0, 1, 1]}, now), "zone": None}
    assert [core.ingest(json.dumps(e), now) for e in (bad, nameless)] == ["rejected", "rejected"]
    for version in ("aabbccddeeff", "1.2.3-rc1x"):
        e = doc("sensor.adapter", {"adapter": "x", "version": version, "synthetic": True, "requires_hardware": False,
                                   "timestamp_precision_ms": 1}, now)
        assert core.ingest(json.dumps(e), now) == ("accepted" if version == "1.2.3-rc1x" else "rejected")
    with pytest.raises(ValueError):
        core.set_retention({"audit": 1}, now, "admin")
    for rate in (-1, float("nan")):
        with pytest.raises(ValueError):
            CoreService(node_rate=rate)
    # withdrawal notices are removed with the data they guard
    notice = doc("presence.enrolled_device", {"enrollment_ref": "r", "present": False, "withdrawn": True}, now)
    core.ingest(json.dumps(notice), now)
    assert core.db.execute("SELECT COUNT(*) FROM presence_withdrawals").fetchone()[0] == 1
    core.apply_retention(now + timedelta(days=9))
    assert core.db.execute("SELECT COUNT(*) FROM presence_withdrawals").fetchone()[0] == 0


def test_viewers_cannot_read_zones_through_the_events_route_and_old_zones_fade(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    db, auth, pw = str(tmp_path / "c.db"), str(tmp_path / "a.db"), "a long enough password"
    store = AuthStore(auth)
    for role in ("viewer", "operator"):
        store.set_user(role, pw, role)
    core, now = CoreService(db), datetime.now(timezone.utc)
    for name, age in (("fresh", 0), ("masked-since", 5)):
        e = doc("sensor.zones", {"polygon": [0, 0, 1, 0, 1, 1]}, now - timedelta(hours=age))
        e["zone"] = name
        core.ingest(json.dumps(e), now)
    core.close()
    app = create_app(db, auth, secure_cookie=False, metrics_token="tok")

    def client(role):
        c = TestClient(app, base_url="http://localhost")
        c.post("/api/login", json={"username": role, "password": pw}, headers={"x-signalweave": "1"})
        return c

    assert client("viewer").get("/api/events?type=sensor.zones").json() == []
    assert [z["zone"] for z in client("operator").get("/api/zones").json()] == ["fresh"]
    assert client("viewer").get("/metrics", headers={"authorization": "Bearer é".encode("latin-1")}).status_code == 404
    assert client("viewer").get("/metrics", headers={"authorization": "Bearer tok"}).status_code == 200


def test_summary_queries_read_only_what_the_analytics_use():
    """The long-range summary loads camera health and the rain flag only; the answers must not change."""
    core = CoreService()
    now = T0 + timedelta(days=3)
    sent = [{**doc("sensor.health", {"state": "ok", "poll_ms": 1.0}, T0 + timedelta(hours=h)), "sensor_id": sid}
            for h in range(4) for sid in ("front-cam", "gps-1", "x_cam")]
    sent += [{**doc("sensor.health", {"state": "failed"}, T0 + timedelta(hours=9)), "sensor_id": "front-cam"},
             rain(0, True), rain(1, False), doc("weather.observation", {"temp_c": 5}, T0 + timedelta(days=2))]
    for i, e in enumerate(sent):
        e["event_id"] = f"event-{i:04d}"
        assert core.ingest(json.dumps(e), now) == "accepted"
    since = T0.isoformat().replace("+00:00", "Z")
    health = core.camera_health(since)
    assert {e["sensor_id"] for e in health} == {"front-cam"} and len(health) == 5  # "x_cam" has no "-cam" suffix
    assert health == [e for e in core.events("sensor.health", since=since) if e["sensor_id"] == "front-cam"]
    rains = core.rain_observations(since)
    assert [r["metadata"]["raining"] for r in rains] == [True, False]  # the observation without a flag is left out
    assert core.rain_observations((T0 + timedelta(days=1)).isoformat().replace("+00:00", "Z")) == rains[1:]
    assert weather_effect({"2026-01-05": 3, "2026-01-06": 9}, rains) == weather_effect(
        {"2026-01-05": 3, "2026-01-06": 9}, core.events("weather.observation", since=since))


def test_baseline_with_no_required_history_does_not_crash():
    """min_history=0 used to reach median([]) on the first day of a weekday and raise StatisticsError."""
    from signalweave_analytics.baseline import detect_anomalies
    out = detect_anomalies({"2026-01-01": 1, "2026-01-08": 1, "2026-01-15": 5}, min_history=0)
    assert [r["status"] for r in out][0] == "insufficient_data" and out[-1]["baseline"] == 1


@pytest.mark.parametrize("given, shown", [("0.0.1-0123456789ab", "0.0.1-0123456789ab"), ("", "unknown"),
                                          ('x"} 1\nevil 2', "unknown"), ("a" * 65, "unknown")])
def test_the_version_of_the_image_is_reported_only_in_a_plain_form(given, shown):
    done = subprocess.run([sys.executable, "-c", "from signalweave_api.app import VERSION; print(VERSION)"], text=True,
                          capture_output=True, timeout=60, env={**os.environ, "SW_VERSION": given,
                                                                "PYTHONPATH": os.pathsep.join(sys.path)})
    assert done.stdout.strip() == shown, done.stderr
