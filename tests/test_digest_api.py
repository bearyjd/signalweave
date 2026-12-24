"""GET /api/digest and the baseline in /api/summary: roles, sources, time zones, and a camera outage."""
import json
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_analytics.digest import hour_floor
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService, cameras
from signalweave_events import format_ts, make_event

PW = "correct horse battery"
H = {"x-signalweave": "1"}
HOUR = timedelta(hours=1)


def put(core, kind, at, meta, *, sensor="front-cam", node="n1", synthetic=False):
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=at, adapter="a", metadata=meta,
                   synthetic=synthetic)
    assert core.ingest(json.dumps(e.to_dict()), at) == "accepted"


def build(tmp_path, populate=None):
    db = str(tmp_path / "core.db")
    core = CoreService(db)
    if populate:
        populate(core)
    cameras.update(core, datetime.now(timezone.utc))
    core.close()
    store = AuthStore(str(tmp_path / "auth.db"))
    for role in ("viewer", "operator"):
        store.set_user(role, PW, role)
    return create_app(db, str(tmp_path / "auth.db"), secure_cookie=False)


def client(app, role="viewer"):
    c = TestClient(app, base_url="http://localhost")
    assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
    return c


def test_digest_needs_a_session_and_checks_its_arguments(tmp_path):
    app = build(tmp_path)
    assert TestClient(app, base_url="http://localhost").get("/api/digest").status_code == 401
    c = client(app)
    assert c.get("/api/digest?tz=Not/AZone").status_code == 422
    assert c.get("/api/digest?hours=0").status_code == 422 and c.get("/api/digest?hours=73").status_code == 422
    assert c.get("/api/digest?source=imaginary").status_code == 422


def test_empty_server_digest(tmp_path):
    d = client(build(tmp_path)).get("/api/digest?tz=UTC").json()
    assert d["experimental"] is True and d["arrivals"] == 0 and d["window"]["hours"] == 24 and len(d["hours"]) == 24
    assert d["counts"]["incomplete"] == 24 and d["unusual"] == [] and d["gaps"] == []
    assert d["lines"][0].startswith("Arrivals: not known for the 24 hours from ")  # nobody was watching: no 0
    assert d["coverage"]["state"] == "unknown" and [g["reason"] for g in d["coverage"]["gaps"]] == ["no_camera"]
    assert d["provenance"] == {"real": 0, "simulated": 0, "mixed": False}
    # no delivery of any kind is offered
    c = client(build(tmp_path))
    assert all(c.get(f"/api/digest/{x}").status_code in (404, 405) for x in ("send", "subscribe"))


def test_digest_with_a_camera_outage(tmp_path):
    now = datetime.now(timezone.utc)
    end = hour_floor(now, timezone.utc)
    down_from, down_to = end - 10 * HOUR + timedelta(minutes=5), end - 8 * HOUR - timedelta(minutes=5)

    def populate(core):
        # 28 days: three earlier same-weekday days whatever the weekday
        day = end - timedelta(days=28)
        n = 0
        while day < end:
            quiet = (end - 3 * HOUR <= day < end - 2 * HOUR) or (end - 10 * HOUR <= day < end - 8 * HOUR)
            for j in range(0 if quiet else 8):  # quiet: the outage hours, and one hour with the camera up
                n += 1
                put(core, "vision.vehicle.entered", day + timedelta(minutes=j * 7), {"track_id": f"t{n}"})
            day += HOUR
        t = end - timedelta(days=28)  # beats on the quarter hours: the silence runs from end-10h to end-8h
        # last, and up to the time that it is then: a slow machine takes minutes for all this
        # also the one of the full hour itself: just after it, the last quarter would else count as not watched
        while t <= datetime.now(timezone.utc):
            if not down_from < t < down_to:
                put(core, "sensor.health", t, {"state": "ok", "poll_ms": 1.0})
            t += timedelta(minutes=15)

    app = build(tmp_path, populate)
    d = client(app).get("/api/digest?tz=UTC").json()
    if d["window"]["end"] != format_ts(end):
        pytest.skip("an hour boundary passed while the test ran")
    by = {h["start"]: h for h in d["hours"]}
    for k in (9, 10):  # the two hours the silence covers
        assert by[format_ts(end - k * HOUR)]["status"] == "incomplete", k
    up_quiet = by[format_ts(end - 3 * HOUR)]
    assert up_quiet["count"] == 0 and up_quiet["status"] == "unusual_low"
    assert up_quiet["expected"][0] <= 8 <= up_quiet["expected"][1]
    assert [h["start"] for h in d["unusual"]] == [up_quiet["start"]] and d["counts"]["incomplete"] == 2
    assert d["gaps"][0]["sensor_id"] == "front-cam" and d["gaps"][0]["incomplete_hours"] == 2
    assert any(line.startswith("Hours not judged because not every camera is known to have been watching: 2.")
               for line in d["lines"])
    assert "left out of the typical values" in " ".join(d["lines"]) and d["rule"].startswith("Watched means")
    # the quiet outage hours are in no cell's typical value: the same hour of the week on this day reads 8, not 0
    s = client(app).get("/api/summary?days=30&tz=UTC").json()["baseline_hour_of_week"]
    cut = (end - 9 * HOUR).astimezone(timezone.utc)
    assert s["all"][cut.weekday()][cut.hour] == 8
    # one day is left out of it: the day of the outage, or if that is today, which is in no baseline, the first day,
    # on which the camera did not yet report in that hour
    assert s["outage_hours"]["all"][cut.weekday()][cut.hour] == 1
    # the viewer and the operator see the same digest; the source filter finds no simulated data
    again = client(app, "operator").get("/api/digest?tz=UTC").json()
    if again["window"] != d["window"]:
        pytest.skip("an hour boundary passed while the test ran")
    assert again["lines"] == d["lines"]
    sim = client(app).get("/api/digest?tz=UTC&source=simulated").json()
    assert sim["arrivals"] == 0 and sim["source"] == "simulated"


def test_summary_baseline_excludes_an_outage_on_a_past_day_at_any_time_of_day(tmp_path):
    """The outage is two days back, so it is inside the baseline whatever hour this runs at."""
    now = datetime.now(timezone.utc)
    midnight = hour_floor(now, timezone.utc).replace(hour=0)
    down = midnight - timedelta(days=2) + 12 * HOUR  # silent from 12:05 to 13:55 that day
    down_from, down_to = down + timedelta(minutes=5), down + 2 * HOUR - timedelta(minutes=5)

    def populate(core):
        t = midnight - timedelta(days=28)
        while t < now - timedelta(minutes=1):
            if not down_from < t < down_to:
                put(core, "sensor.health", t, {"state": "ok", "poll_ms": 1.0})
            t += timedelta(minutes=15)
        h, n = midnight - timedelta(days=28), 0
        while h < midnight:
            for j in range(0 if down <= h < down + 2 * HOUR else 8):
                n += 1
                put(core, "vision.vehicle.entered", h + timedelta(minutes=j * 7), {"track_id": f"t{n}"})
            h += HOUR

    s = client(build(tmp_path, populate)).get("/api/summary?days=30&tz=UTC").json()["baseline_hour_of_week"]
    wd = down.weekday()
    for hour in (12, 13):
        assert s["outage_hours"]["all"][wd][hour] == 1, hour  # fails if outages are not passed to the baseline
        assert s["all"][wd][hour] == 8, hour  # the quiet outage hours are not in the typical value


def test_digest_in_another_time_zone_has_the_same_real_hours(tmp_path):
    c = client(build(tmp_path))
    utc, kir = c.get("/api/digest?tz=UTC").json(), c.get("/api/digest?tz=Asia/Kolkata").json()
    assert len(utc["hours"]) == len(kir["hours"]) == 24
    assert kir["window"]["timezone"] == "Asia/Kolkata" and kir["window"]["end"].endswith(":30:00Z")  # +05:30
    assert kir["hours"][0]["local"].endswith(":00")
