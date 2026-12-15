"""Regression tests for the findings of the correctness review."""
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from signalweave_analytics import arrivals_by_day, detect_anomalies, occupancy_series
from signalweave_core import CoreService
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool
from signalweave_events import make_event
from signalweave_sdk import SensorAdapter
from signalweave_sdk.simulated import SimulatedAdapter

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)


def at(s):
    return T0 + timedelta(seconds=s)


def vehicle(action, track, when, node="n", **kw):
    return make_event(sensor_id="cam", node_id=node, event_type=f"vision.vehicle.{action}", when=when,
                      adapter="t", metadata={"track_id": track}, **kw).to_dict()


def health(state, when, **meta):
    return make_event(sensor_id="cam", node_id="n", event_type="sensor.health", when=when, adapter="t",
                      metadata={"state": state, **meta}).to_dict()


class Scripted(SensorAdapter):
    """poll() plays a script: an exception is raised, a list is returned."""

    def __init__(self, script):
        super().__init__("dev", "n", {})
        self.script = iter(script)

    def capabilities(self):
        raise NotImplementedError

    def poll(self, now):
        step = next(self.script, [])
        if isinstance(step, Exception):
            raise step
        return step


def run_node(adapter, times, **kw):
    t = MemoryTransport()
    node = EdgeNode("n", [adapter], PrivacyFilter(PrivacyPolicy(), "n"), Spool(), t, **kw)
    node.start()
    for s in times:
        node.tick(at(s))
    return [json.loads(p)["metadata"] for _, p in t.log]


def test_a_device_that_keeps_failing_is_reported_failed_not_flapping():
    # reading fails every other poll; the polls in between return nothing
    script = [OSError() if i % 2 == 0 else [] for i in range(12)]
    states = [m["state"] for m in run_node(Scripted(script), range(0, 120, 10))]
    assert states == ["degraded", "failed"]


def test_a_quiet_device_recovers_after_a_settling_period_and_one_with_data_at_once():
    states = [m["state"] for m in run_node(Scripted([OSError()]), range(0, 200, 10), heartbeat_s=0)]
    assert states == ["degraded", "recovered"]
    data = make_event(sensor_id="dev", node_id="n", event_type="weather.observation", when=T0, adapter="t",
                      metadata={"temp_c": 1})
    sent = run_node(Scripted([OSError(), [data]]), [0, 10], heartbeat_s=0)
    assert [m.get("state") for m in sent] == ["degraded", None, "recovered"]


def test_heartbeats_resume_when_the_clock_steps_backwards():
    beats = run_node(Scripted([]), [1000, 1010, 100], heartbeat_s=300)
    assert [m.get("started", False) for m in beats] == [True, False]


def test_a_restarted_simulator_does_not_reuse_event_ids():
    class One(SimulatedAdapter):
        def capabilities(self):
            raise NotImplementedError

        def poll(self, now):
            return []

        def generate(self, now):
            return [self.mk("weather.observation", now, metadata={"temp_c": 1}, stage="raw")]

    first = One("s", "n", {"seed": 1}).generate(at(0))[0].event_id
    again = One("s", "n", {"seed": 1}).generate(at(0))[0].event_id
    later = One("s", "n", {"seed": 1}).generate(at(60))[0].event_id
    assert first == again != later


def test_vehicles_present_is_the_set_of_unmatched_entries():
    core = CoreService()
    for d in (vehicle("entered", "a", at(0)), vehicle("entered", "b", at(10)), vehicle("exited", "b", at(20)),
              vehicle("exited", "ghost", at(30))):  # an exit with no entry must not cancel a real car
        assert core.ingest(json.dumps(d), at(60)) == "accepted"
    assert core.vehicles_present(at(60)) == 1
    assert core.vehicles_present(at(60) + timedelta(days=8)) == 0
    core.ingest(json.dumps(health("ok", at(40), started=True)), at(60))  # node restarted: track "a" is gone
    core.ingest(json.dumps(vehicle("entered", "c", at(50))), at(60))
    assert core.vehicles_present(at(60)) == 1
    for d in (vehicle("exited", "c", at(55), zone="street"), vehicle("entered", "c", at(55), zone="driveway")):
        core.ingest(json.dumps(d), at(60))  # moving between zones is not leaving
    assert core.vehicles_present(at(60)) == 1


def test_occupancy_follows_instants_across_the_repeated_hour():
    start = datetime(2026, 11, 1, 5, 50, tzinfo=timezone.utc)  # 01:50 EDT; clocks go back at 06:00 UTC
    evs = [vehicle("entered", "a", start), vehicle("exited", "a", start + timedelta(minutes=20))]
    assert max(occupancy_series(evs, tz=ZoneInfo("America/New_York")).values()) == 1


def test_a_visit_that_changes_zone_is_one_arrival():
    evs = [vehicle("entered", "a", at(0), zone="street"), vehicle("entered", "a", at(5), zone="driveway")]
    assert arrivals_by_day(evs) == {"2026-01-05": 1}


def test_outage_days_do_not_enter_the_baseline():
    days = [f"2026-{d}" for d in ("01-05", "01-12", "01-19", "01-26", "02-02", "02-09", "02-16")]
    daily = dict(zip(days, [10, 10, 0, 0, 0, 10, 10], strict=True))
    out = detect_anomalies(daily, incomplete_days=set(days[2:5]))
    assert out[-1]["baseline"] == 10 and out[-1]["status"] == "normal"


def test_a_car_jittering_on_a_zone_edge_arrives_once():
    from signalweave_adapter_vision.detector import Detection
    from signalweave_adapter_vision.tracker import Tracker
    from signalweave_adapter_vision.zones import parse_zones

    tracker = Tracker(parse_zones([{"name": "drive", "polygon": [[0, 0.5], [1, 0.5], [1, 1], [0, 1]]}]))
    moves = []
    for i in range(60):  # the foot of the box hovers either side of y=0.5
        foot = 0.505 if i < 5 or i % 2 else 0.495
        moves += tracker.update([Detection("vehicle", (0.4, foot - 0.2, 0.6, foot), 0.9, "car")], at(i))
    assert [t.action for t in moves] == ["entered"]
    for i in range(60, 70):  # then it really leaves
        moves += tracker.update([Detection("vehicle", (0.4, 0.25, 0.6, 0.45), 0.9, "car")], at(i))
    assert [t.action for t in moves] == ["entered", "exited"]


def test_a_live_camera_recovers_after_a_long_dropout(monkeypatch):
    camera = pytest.importorskip("signalweave_adapter_vision.camera")
    cam = camera.CameraAdapter("cam", "n", {"source": "rtsp://x"}, detector=type("D", (), {
        "detect": lambda self, f: []})())

    class Reader:
        def __init__(self):
            self.new, self.received = threading.Event(), 0

        def read(self):
            return None  # the worker takes nothing; frames "arrive" through `received`

        def close(self, wait=0.2):
            pass

    opened = []  # a new reader for every opening: nothing received yet, as with a real camera

    def reopen():
        opened.append(Reader())
        cam._reader = opened[-1]

    monkeypatch.setattr(cam, "_open", reopen)

    cam.poll(at(0))
    opened[-1].received += 1
    cam.poll(at(1))
    with pytest.raises(TimeoutError):
        cam.poll(at(20))
    assert cam.poll(at(30)) == []  # reopened: a fresh grace period, not an immediate timeout
    assert len(opened) == 2
    opened[-1].received += 1
    cam.poll(at(35))
    assert cam._reader is not None
    cam._close()
    cam.poll(at(40))  # a camera that never delivers a first frame must also fail
    with pytest.raises(TimeoutError):
        cam.poll(at(60))


def test_a_fast_clock_node_does_not_make_the_others_look_silent(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    db, auth = str(tmp_path / "c.db"), str(tmp_path / "a.db")
    AuthStore(auth).set_user("v", "a long enough password", "viewer")
    now = datetime.now(timezone.utc)
    core = CoreService(db)
    for node, when in (("slow", now - timedelta(minutes=1)), ("fast", now + timedelta(minutes=50))):
        core.ingest(json.dumps(make_event(sensor_id=node, node_id=node, event_type="weather.observation",
                                          when=when, adapter="t", metadata={"temp_c": 1}).to_dict()), now)
    for i in range(900):
        core.ingest(json.dumps(make_event(
            sensor_id="sdr", node_id="slow", event_type="rf.band_power", when=now - timedelta(seconds=i),
            adapter="t", metadata={"band": "a" if i % 3 else "b", "power_dbm": -80, "noise_floor_dbm": -90,
                                   "occupancy": 0.1}).to_dict()), now)
    core.close()
    c = TestClient(create_app(db, auth, secure_cookie=False), base_url="http://localhost")
    c.post("/api/login", json={"username": "v", "password": "a long enough password"},
           headers={"x-signalweave": "1"})
    assert c.get("/api/sensors").json()["slow"]["stale"] is False
    rf = c.get("/api/rf?hours=24").json()["band_power"]
    assert len(rf["a"]) == 600 and len(rf["b"]) == 300  # one busy band cannot crowd out another


def test_an_event_ahead_of_cores_clock_is_kept_by_the_edge_until_it_is_due():
    from signalweave_core.mqtt_ingest import handle

    core, d = CoreService(), vehicle("entered", "a", at(7200))
    for _ in range(3):  # not acknowledged, and noted once rather than on every retry
        assert handle(core, "signalweave/v1/n/events", json.dumps(d).encode(), at(0)) is None
    assert len(core.audit_log()) == 1
    assert handle(core, "signalweave/v1/n/events", json.dumps(d).encode(), at(7200)) is not None
    assert len(core.events()) == 1


def test_a_failed_cameras_vehicles_come_back_when_it_recovers():
    core = CoreService()
    for d in (vehicle("entered", "a", at(0)), health("failed", at(10))):
        core.ingest(json.dumps(d), at(60))
    assert core.vehicles_present(at(60)) == 0
    core.ingest(json.dumps(health("recovered", at(20))), at(60))
    assert core.vehicles_present(at(60)) == 1


def presence(present, when, **meta):
    return json.dumps(make_event(sensor_id="lan", node_id="n", event_type="presence.enrolled_device",
                                 when=when, adapter="t",
                                 metadata={"enrollment_ref": "phone", "present": present, **meta}).to_dict())


def test_withdrawal_cannot_be_undone_and_spares_a_later_enrollment():
    core = CoreService()
    old, notice, new = presence(True, at(0)), presence(False, at(10), withdrawn=True), presence(True, at(20))
    for d in (old, new, notice):  # the notice arrives after data from a re-enrollment
        core.ingest(d, at(60))
    assert [e["timestamp"] for e in core.events()] == [json.loads(notice)["timestamp"], json.loads(new)["timestamp"]]
    assert core.ingest(old, at(60)) == "rejected"  # a late redelivery
    assert core.ingest(notice, at(60)) == "duplicate" and len(core.events()) == 2


def test_nested_zones_and_one_frame_jitter_into_a_zone():
    from signalweave_adapter_vision.detector import Detection
    from signalweave_adapter_vision.tracker import Tracker
    from signalweave_adapter_vision.zones import parse_zones

    def see(tracker, foot_x, i):
        return tracker.update([Detection("vehicle", (foot_x - 0.2, 0.3, foot_x + 0.2, 0.6), 0.9, "car")], at(i))

    yard = [{"name": "door", "polygon": [[0.5, 0], [0.7, 0], [0.7, 1], [0.5, 1]]},
            {"name": "yard", "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]]}]
    tracker, moves = Tracker(parse_zones(yard)), []
    for i, x in enumerate([0.3] * 4 + [0.4, 0.45, 0.55, 0.6, 0.6, 0.6, 0.6]):
        moves += see(tracker, x, i)
    assert [(m.action, m.zone) for m in moves] == [("entered", "yard"), ("exited", "yard"), ("entered", "door")]

    tracker, moves = Tracker(parse_zones(yard[:1])), []
    for i, x in enumerate([0.3, 0.35, 0.4, 0.45, 0.45, 0.6, 0.45, 0.45, 0.45]):
        moves += see(tracker, x, i)
    assert moves == []


@pytest.mark.parametrize("name", ["front.yard", "2nd-drive", "aa:bb:cc:dd:ee:ff"])
def test_zone_names_that_core_would_refuse_fail_at_startup(name):
    from signalweave_adapter_vision.zones import parse_zones

    with pytest.raises(ValueError):
        parse_zones([{"name": name, "polygon": [[0, 0], [1, 0], [1, 1]]}])


def test_timeouts_still_work_after_the_clock_steps_back(monkeypatch):
    camera = pytest.importorskip("signalweave_adapter_vision.camera")
    cam = camera.CameraAdapter("cam", "n", {"source": "rtsp://x"}, detector=object())
    silent = type("R", (), {"new": threading.Event(), "received": 0, "read": lambda self: None,
                            "close": lambda self, wait=0.2: None})()
    monkeypatch.setattr(cam, "_open", lambda: setattr(cam, "_reader", silent))
    cam.poll(at(3600))
    cam.poll(at(0))
    with pytest.raises(TimeoutError):
        cam.poll(at(20))
    with pytest.raises(ConnectionError, match="waiting"):  # backs off instead of reopening every tick
        cam.poll(at(21))


def test_opening_an_unreachable_camera_does_not_block_polling():
    camera = pytest.importorskip("signalweave_adapter_vision.camera")
    release, released = threading.Event(), threading.Event()

    class Hanging:
        def isOpened(self):  # noqa: N802 - OpenCV's name
            return False

        def release(self):
            released.set()

    def slow_open():
        release.wait(5)
        return Hanging()

    started = time.monotonic()
    reader = camera._LiveReader(slow_open)
    assert reader.read() is None
    reader.close()
    assert time.monotonic() - started < 1 and not released.is_set()
    release.set()
    assert released.wait(2)
