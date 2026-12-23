"""Simulated and real data told apart by the API: source filter, provenance counts, first-run state, progress."""
import json
import sys
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService, cameras
from signalweave_events import make_event
from signalweave_sim import Scenario, run_scenario

PW = "correct horse battery"
H = {"x-signalweave": "1"}
NOW = datetime(2000, 1, 1, tzinfo=timezone.utc)  # placeholder: _fresh_clock sets the real time before each test
# the scenario's own sensors must be silent now (stale after 15 minutes). It ends at midnight, so within half an hour
# after midnight UTC it is started one day earlier (this failed between 00:00 and 00:15 UTC).
START = NOW  # placeholder, see _fresh_clock


@pytest.fixture(autouse=True)
def _fresh_clock(monkeypatch):
    """Seeds are relative to NOW and the API judges staleness by the real clock (15 minutes). A NOW taken when the
    file was imported drifted past that on a slow full run (PostgreSQL: 40 minutes) and sensors read as silent."""
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(sys.modules[__name__], "NOW", now)
    monkeypatch.setattr(sys.modules[__name__], "START",
                        (now - timedelta(minutes=30)).replace(hour=0, minute=0, second=0, microsecond=0)
                        - timedelta(days=3))


def say(core, sensor, node, *, synthetic, minutes_ago=1, kind="gps.fix", meta=None, adapter="a"):
    at = NOW - timedelta(minutes=minutes_ago)
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=at, adapter=adapter,
                   metadata=meta or {"fix": "3d"}, synthetic=synthetic)
    assert core.ingest(json.dumps(e.to_dict()), at) == "accepted"


def build(tmp_path, *, simulated=False, real=False):
    db = str(tmp_path / "core.db")
    if simulated:
        run_scenario(Scenario(days=3, start=START, tick_s=600, period_s=600, db_path=db)).core.close()
    core = CoreService(db)
    if real:  # one real camera: an arrival an hour ago and its heartbeat, on a node of its own
        say(core, "real-cam", "real", synthetic=False, minutes_ago=60, kind="vision.vehicle.entered",
            meta={"track_id": "t1", "category": "car", "color": "red"})
        say(core, "real-cam", "real", synthetic=False, kind="sensor.health", meta={"state": "ok", "poll_ms": 3.0})
    if simulated:  # the scenario ended days ago: one simulated sensor is reporting now
        say(core, "sim-gps", "sim", synthetic=True)
    core.close()
    store = AuthStore(str(tmp_path / "auth.db"))
    for role in ("viewer", "operator"):
        store.set_user(role, PW, role)
    return create_app(db, str(tmp_path / "auth.db"), secure_cookie=False)


def client(app, role="viewer"):
    c = TestClient(app, base_url="http://localhost")
    assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
    return c


def test_empty_server(tmp_path):
    c = client(build(tmp_path))
    fr = c.get("/api/first-run").json()
    assert (fr["state"], fr["next_step"], fr["sensors"]) == ("empty", "start_edge", {"simulated": 0, "real": 0})
    s = c.get("/api/summary").json()
    assert s["provenance"] == {"real": 0, "simulated": 0, "mixed": False} and s["source"] == "all"
    p = c.get("/api/progress").json()
    assert [f["status"] for f in p["features"]] == ["no_data", "no_data", "no_data"]
    assert all(f["text"] for f in p["features"])


def test_simulated_only(tmp_path):
    c = client(build(tmp_path, simulated=True))
    fr = c.get("/api/first-run").json()
    assert fr["state"] == "simulated" and fr["next_step"] == "enable_real" and fr["sensors"] == {
        "simulated": 1, "real": 0}  # the scenario's own sensors went silent days ago
    assert all(v["synthetic"] for v in c.get("/api/sensors").json().values())
    s = c.get("/api/summary").json()
    assert s["provenance"]["real"] == 0 and s["provenance"]["simulated"] > 0 and s["provenance"]["mixed"] is False
    sim = c.get("/api/summary?source=simulated").json()
    assert sim["arrivals_by_day"] == s["arrivals_by_day"] and sim["source"] == "simulated"
    real = c.get("/api/summary?source=real").json()
    assert real["arrivals_by_day"] == {} and real["vehicles_present"] == 0 and real["anomalies"] == []


def test_mixed_data_is_labelled_and_separable(tmp_path):
    c = client(build(tmp_path, simulated=True, real=True))
    s_all, s_real, s_sim = (c.get(f"/api/summary?source={k}").json() for k in ("all", "real", "simulated"))
    assert s_all["provenance"]["mixed"] is True and s_all["provenance"] == s_real["provenance"] == s_sim["provenance"]
    assert sum(s_real["arrivals_by_day"].values()) == 1  # the one real arrival, nothing simulated
    assert sum(s_sim["arrivals_by_day"].values()) + 1 == sum(s_all["arrivals_by_day"].values())
    fr = c.get("/api/first-run").json()
    assert fr["state"] == "mixed" and fr["next_step"] == "finish_switching"
    assert fr["sensors"] == {"simulated": 1, "real": 1}
    sensors = c.get("/api/sensors").json()
    assert sensors["real-cam"]["synthetic"] is False
    assert any(v["synthetic"] for k, v in sensors.items() if k != "real-cam")
    assert c.get("/api/progress?source=real").json()["source"] == "real"


def test_a_sensor_switched_to_real_is_real(tmp_path):
    """Same sensor id, simulated before and real after: the newest event decides."""
    app = build(tmp_path)
    core = CoreService(str(tmp_path / "core.db"))
    say(core, "n-gps", "n", synthetic=True, minutes_ago=9)
    say(core, "n-gps", "n", synthetic=False, minutes_ago=2)
    core.close()
    c = client(app)
    assert c.get("/api/sensors").json()["n-gps"]["synthetic"] is False
    assert c.get("/api/first-run").json()["state"] == "real"


def test_silent_simulated_sensor_does_not_hold_the_banner(tmp_path):
    app = build(tmp_path)
    core = CoreService(str(tmp_path / "core.db"))
    say(core, "n-gps", "n", synthetic=True, minutes_ago=300)
    say(core, "m-gps", "m", synthetic=False)
    core.close()
    assert client(app).get("/api/first-run").json()["state"] == "real"


def test_progress_for_a_few_days_of_simulated_history(tmp_path):
    p = client(build(tmp_path, simulated=True)).get("/api/progress").json()
    anomaly, hour, rain = p["features"]
    assert anomaly["id"] == "anomaly_baseline" and anomaly["needed"] == 3 and anomaly["status"] == "collecting"
    assert anomaly["collected"] in (0, 1) and anomaly["first_result"] > p["today"]
    assert hour["status"] == "collecting" and hour["cells_ready"] == 0
    assert rain["id"] == "rain_comparison"
    assert p["timezone"] == "UTC" and p["window_days"] == 35


def test_progress_carries_provenance_so_a_client_can_tell_simulated_from_real(tmp_path):
    mixed_dir, sim_dir = tmp_path / "mixed", tmp_path / "sim"
    mixed_dir.mkdir()
    sim_dir.mkdir()
    c = client(build(mixed_dir, simulated=True, real=True))
    for source in ("all", "real", "simulated"):  # the label describes the data in the window, whichever view is asked
        prov = c.get(f"/api/progress?source={source}").json()["provenance"]
        assert prov["mixed"] is True and prov["real"] >= 1 and prov["simulated"] >= 1
    only = client(build(sim_dir, simulated=True)).get("/api/progress").json()["provenance"]
    assert only["mixed"] is False and only["real"] == 0 and only["simulated"] > 0


def test_progress_follows_the_time_zone_parameter(tmp_path):
    c = client(build(tmp_path, simulated=True))
    utc = c.get("/api/progress?tz=UTC").json()
    kiritimati = c.get("/api/progress?tz=Pacific/Kiritimati").json()  # UTC+14: a different calendar day
    assert kiritimati["timezone"] == "Pacific/Kiritimati"
    assert c.get("/api/progress?tz=Not/AZone").status_code == 422
    assert utc["today"] <= kiritimati["today"]


def test_roles_and_input_checks(tmp_path):
    app = build(tmp_path, simulated=True)
    anon = TestClient(app, base_url="http://localhost")
    for path in ("/api/first-run", "/api/progress", "/api/summary?source=real"):
        assert anon.get(path).status_code == 401
        assert client(app, "viewer").get(path).status_code == 200  # read-only data for every role
    v = client(app, "viewer")
    assert v.get("/api/summary?source=bogus").status_code == 422
    assert v.get("/api/progress?source=bogus").status_code == 422
    assert v.post("/api/first-run", headers=H).status_code == 405


def test_all_sensors_silent_is_not_empty(tmp_path):
    app = build(tmp_path)
    core = CoreService(str(tmp_path / "core.db"))
    say(core, "n-gps", "n", synthetic=False, minutes_ago=300)
    core.close()
    fr = client(app).get("/api/first-run").json()
    assert (fr["state"], fr["next_step"]) == ("silent", "check_edge")


def test_simulated_weather_with_real_arrivals_is_mixed(tmp_path):
    app = build(tmp_path, real=True)
    core = CoreService(str(tmp_path / "core.db"))
    say(core, "wx", "sim", synthetic=True, kind="weather.observation", meta={"temp_c": 5.0, "raining": True})
    core.close()
    s = client(app).get("/api/summary").json()
    assert s["provenance"]["mixed"] is True and s["provenance"]["real"] == 1


def test_metrics_and_home_assistant_keep_simulated_apart(tmp_path):
    from zoneinfo import ZoneInfo

    from signalweave_core import homeassistant
    app = build(tmp_path, simulated=True, real=True)
    r = TestClient(app, base_url="http://localhost").get("/metrics")
    assert r.status_code == 404  # no token configured here: check the helper directly instead
    core = CoreService(str(tmp_path / "core.db"))
    stats = core.storage_stats()["events_by_source"]
    assert any(syn for _, syn, _ in stats) and any(not syn for _, syn, _ in stats)
    msgs = dict(homeassistant.messages(core, NOW, ZoneInfo("UTC")))
    assert msgs["signalweave/v1/state/vehicles_present"] == "1"  # the real camera's, not the simulated visits
    core.close()


def test_home_assistant_labels_simulated_only_data_and_ignores_simulated_sensors(tmp_path):
    from zoneinfo import ZoneInfo

    from signalweave_core import homeassistant
    build(tmp_path, simulated=True)
    core = CoreService(str(tmp_path / "core.db"))
    msgs = dict(homeassistant.messages(core, NOW, ZoneInfo("UTC")))
    assert msgs["signalweave/v1/state/data_source"] == "simulated only"
    assert msgs["signalweave/v1/state/silent_sensors"] == "0"  # simulated sensors are not silent real ones
    assert json.loads(msgs["homeassistant/sensor/signalweave_data_source/config"])["name"] == "Data source"
    core.close()
    mixed = tmp_path / "m"
    mixed.mkdir()
    build(mixed, simulated=True, real=True)
    core = CoreService(str(mixed / "core.db"))
    assert dict(homeassistant.messages(core, NOW, ZoneInfo("UTC")))["signalweave/v1/state/data_source"] == "mixed"
    core.close()


def test_radio_data_can_be_told_apart_by_source(tmp_path):
    db = str(tmp_path / "core.db")
    core = CoreService(db)
    meta = {"band": "ism_915", "noise_floor_dbm": -90, "occupancy": 0.9}
    say(core, "sdr", "n", synthetic=True, kind="rf.band_power", meta={**meta, "power_dbm": -70}, minutes_ago=3)
    say(core, "sdr", "n", synthetic=False, kind="rf.band_power", meta={**meta, "power_dbm": -40}, minutes_ago=2)
    core.close()
    AuthStore(str(tmp_path / "auth.db")).set_user("viewer", PW, "viewer")
    c = client(create_app(db, str(tmp_path / "auth.db"), secure_cookie=False))
    power = {s: [p[1] for p in c.get(f"/api/rf?hours=24&source={s}").json()["band_power"].get("ism_915", [])]
             for s in ("all", "real", "simulated")}
    assert power == {"all": [-70, -40], "real": [-40], "simulated": [-70]}
    both = c.get("/api/rf?hours=24&source=real").json()
    assert both["source"] == "real" and both["provenance"] == {"real": 1, "simulated": 1}  # the counts stay whole
    assert c.get("/api/rf?source=bogus").status_code == 422


def test_overview_vehicles_present_is_labelled_when_an_older_simulated_visit_is_counted(tmp_path):
    """A simulated scenario ended 2 days ago leaving 3 unmatched entries, one real vehicle entered today: the
    one-day summary must say `mixed`, because `vehicles_present` looks back a week."""
    app = build(tmp_path)
    core = CoreService(str(tmp_path / "core.db"))
    for i in range(3):
        say(core, "sim-cam", "sim", synthetic=True, minutes_ago=2 * 1440 + i, kind="vision.vehicle.entered",
            meta={"track_id": f"s{i}", "category": "car", "color": "red"})
    say(core, "real-cam", "real", synthetic=False, minutes_ago=30, kind="vision.vehicle.entered",
        meta={"track_id": "r1", "category": "car", "color": "red"})
    core.close()
    c = client(app)
    one = c.get("/api/summary?days=1").json()
    assert one["vehicles_present"] == 4
    assert one["provenance"]["mixed"] is True and one["provenance"]["simulated"] == 3  # the span it counted over
    assert c.get("/api/summary?days=1&source=real").json()["vehicles_present"] == 1
    assert c.get("/api/summary?days=1&source=simulated").json()["vehicles_present"] == 3


def _camera_says(core, vision, vehicles, synthetic=False, **when):
    say(core, "n-cam", "n", synthetic=synthetic, kind="sensor.adapter", adapter="edge-supervisor", **when, meta={
        "adapter": "camera", "version": "1.0", "synthetic": synthetic, "requires_hardware": True,
        "timestamp_precision_ms": 200.0, "vision_events": vision, "vehicle_events": vehicles})


def _quiet_camera_days(core, days=9, synthetic=False):
    for d in range(days, -1, -1):
        for m in range(0, 1440, 10):
            at = NOW - timedelta(days=d) - timedelta(minutes=m)
            if at > NOW:
                continue
            e = make_event(sensor_id="n-cam", node_id="n", event_type="sensor.health", when=at, adapter="a",
                           metadata={"state": "ok"}, synthetic=synthetic)
            core.ingest(json.dumps(e.to_dict()), at)


def test_progress_says_a_motion_camera_needs_a_vehicle_detector(tmp_path):
    app = build(tmp_path)
    core = CoreService(str(tmp_path / "core.db"))
    _camera_says(core, True, False)  # detector = motion: motion.detected only
    _quiet_camera_days(core)
    core.close()
    p = client(app).get("/api/progress?days=35").json()
    assert p["needs_detector"] is True
    for f in p["features"]:
        assert f["status"] == "needs_detector" and "needs a vehicle detector" in f["text"]
        assert "An admin can set up a vehicle detector" in f["text"]
        assert f.get("first_result") is None and f.get("complete_on") is None


def test_progress_keeps_its_dates_for_a_camera_that_can_see_vehicles(tmp_path):
    app = build(tmp_path)
    core = CoreService(str(tmp_path / "core.db"))
    _camera_says(core, True, True)  # yolox: a quiet day is data
    _quiet_camera_days(core)
    core.close()
    p = client(app).get("/api/progress?days=35").json()
    assert p["needs_detector"] is False and p["features"][0]["status"] != "needs_detector"


def test_needs_detector_follows_the_source_and_unknown_nodes_are_not_judged(tmp_path):
    app = build(tmp_path)
    core = CoreService(str(tmp_path / "core.db"))
    _camera_says(core, True, False)  # a real motion camera
    say(core, "s-cam", "s", synthetic=True, kind="sensor.adapter", adapter="edge-supervisor", meta={
        "adapter": "sim-vision", "version": "1.0", "synthetic": True, "requires_hardware": False,
        "timestamp_precision_ms": 1.0, "vision_events": True, "vehicle_events": True})
    core.close()
    c = client(app)
    assert c.get("/api/progress?source=real").json()["needs_detector"] is True
    assert c.get("/api/progress?source=simulated").json()["needs_detector"] is False
    assert c.get("/api/progress?source=all").json()["needs_detector"] is False  # the simulated camera sees vehicles
    core = CoreService(str(tmp_path / "core.db"))  # an older node: no such keys
    say(core, "o-cam", "o", synthetic=False, kind="sensor.adapter", adapter="edge-supervisor", minutes_ago=0, meta={
        "adapter": "camera", "version": "1.0", "synthetic": False, "requires_hardware": True,
        "timestamp_precision_ms": 200.0})
    core.close()
    assert c.get("/api/progress?source=real").json()["needs_detector"] is True  # still: the known one decides


def test_metrics_stale_count_ignores_simulated_sensors(tmp_path):
    """After a switch to real sensors the silent simulated ones must not keep the alert metric above zero."""
    db = str(tmp_path / "core.db")
    core = CoreService(db)
    say(core, "n-gps", "n", synthetic=True, minutes_ago=300)  # silent simulated sensor
    say(core, "n-cam", "n", synthetic=False, minutes_ago=300, kind="sensor.health",
        meta={"state": "ok", "poll_ms": 3.0})
    core.close()
    AuthStore(str(tmp_path / "auth.db"))
    app = create_app(db, str(tmp_path / "auth.db"), secure_cookie=False, metrics_token="tok")
    c = TestClient(app, base_url="http://localhost")
    r = c.get("/metrics", headers={"authorization": "Bearer tok"})
    assert r.status_code == 200
    text = r.text
    line = [x for x in text.splitlines() if x.startswith("signalweave_sensors_stale")][0]
    assert line == "signalweave_sensors_stale 1"  # only the real camera is silent


def test_rain_comparison_in_the_real_view_says_there_is_no_real_weather_source(tmp_path):
    c = client(build(tmp_path, simulated=True, real=True))
    rain = c.get("/api/progress?source=real").json()["features"][2]
    assert rain["status"] == "no_source" and "no real weather source" in rain["text"]
    assert "needs 3 wet" not in rain["text"] and "depends on the weather" not in rain["text"]
    sim = c.get("/api/progress?source=simulated").json()["features"][2]
    assert sim["status"] != "no_source"


def test_digest_and_baseline_do_not_claim_zero_arrivals_from_a_motion_only_camera(tmp_path):
    """A camera that emits no vehicle events measures nothing: 'not measured', never 'Arrivals: 0' or typical 0."""
    app = build(tmp_path)
    core = CoreService(str(tmp_path / "core.db"))
    _camera_says(core, True, False)
    _quiet_camera_days(core)
    core.close()
    c = client(app)
    d = c.get("/api/digest?tz=UTC").json()
    assert d["needs_detector"] is True and d["arrivals"] is None and d["dwell_median_s"] is None
    assert d["unusual"] == [] and d["counts"]["normal"] == 0
    assert all(h["status"] == "not_measured" and h["count"] is None for h in d["hours"])
    text = " ".join(d["lines"])
    assert "not measured" in text and "Arrivals: 0" not in text and "Unusual hours: none" not in text
    assert "An admin can set up a vehicle detector" in text
    s = c.get("/api/summary?days=35&tz=UTC").json()
    b = s["baseline_hour_of_week"]
    assert s["needs_detector"] is True and b["measured"] is False
    assert all(v is None for row in b["all"] for v in row)
    assert s["anomalies"] == []


def test_digest_and_baseline_unchanged_for_a_camera_that_sees_vehicles(tmp_path):
    app = build(tmp_path)
    core = CoreService(str(tmp_path / "core.db"))
    _camera_says(core, True, True, minutes_ago=10 * 1440)  # as it does from its start on: a quiet day is data
    _quiet_camera_days(core)
    cameras.update(core, NOW)
    core.close()
    c = client(app)
    d = c.get("/api/digest?tz=UTC").json()
    assert d["needs_detector"] is False and d["arrivals"] == 0 and d["lines"][0].startswith("Arrivals: 0 in")
    assert d["coverage"]["state"] == "watched" and d["camera_report_hours"] == 24
    s = c.get("/api/summary?days=35&tz=UTC").json()
    assert s["needs_detector"] is False and s["baseline_hour_of_week"]["measured"] is True


def test_not_measured_follows_the_source(tmp_path):
    app = build(tmp_path)
    core = CoreService(str(tmp_path / "core.db"))
    _camera_says(core, True, False)
    say(core, "s-cam", "s", synthetic=True, kind="sensor.adapter", adapter="edge-supervisor", meta={
        "adapter": "sim-vision", "version": "1.0", "synthetic": True, "requires_hardware": False,
        "timestamp_precision_ms": 1.0, "vision_events": True, "vehicle_events": True})
    core.close()
    c = client(app)
    assert c.get("/api/digest?source=real").json()["needs_detector"] is True
    assert c.get("/api/digest?source=simulated").json()["needs_detector"] is False
    assert c.get("/api/digest?source=all").json()["needs_detector"] is False
