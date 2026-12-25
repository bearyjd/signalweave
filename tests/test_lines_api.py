"""Lines at the API (ADR-0038): who may read them, what a push is refused for, and what the summary says."""
import json
from datetime import datetime, timezone

import pytest
from signalweave_core import cameras
from signalweave_core.privacy_surface import forget, forget_count
from signalweave_core.service import CoreService
from signalweave_events.commands import SAME_NAME

pytest.importorskip("fastapi")
from test_lines import GATE, POINTS, TURNED, YARD  # noqa: E402
from test_viewer_zones import H, Site, stop_clock  # noqa: E402

PUSH = "/api/nodes/pi/settings"


@pytest.fixture
def site(tmp_path):
    s = Site(tmp_path)
    for minutes in (200, 140, 80, 20):
        report(s, minutes, "Drive", lines=("Gate",))
    for minutes in range(200, 0, -4):
        s.ok(minutes)
    s.status(3)
    yield s
    s.core.close()


def report(s, minutes, *zones, lines=(), count=None, **kw):
    s.report(minutes, *zones, **kw)
    if lines or count is not None:
        s.store("sensor.lines", minutes, count=len(lines) if count is None else count, **kw)
    for name in lines:
        s.store("sensor.lines", minutes, zone=name, points=POINTS, **kw)


def push(c, settings, want):
    r = c.post(PUSH, json=settings, headers=H)
    assert r.status_code == want, r.text
    return r.json()


def test_operators_read_the_lines_and_nobody_else(site):
    (line,) = site.client("operator").get("/api/lines").json()
    assert {k: v for k, v in line.items() if k != "described"} == {
        "node_id": "pi", "sensor_id": "a-cam", "line": "Gate", "points": [[0.1, 0.6], [0.9, 0.6]]}
    assert [z["zone"] for z in site.client("operator").get("/api/zones").json()] == ["Drive"]  # no line among them
    assert site.client("viewer").get("/api/lines").status_code == 403  # to an API token it is shut: test_api_tokens.py


def test_a_push_and_its_way_back(site):
    admin = site.client("admin")
    seq = push(admin, {"lines": {"a-cam": [TURNED]}}, 200)["seq"]
    db = CoreService(site.db)
    try:
        prev, = db.db.execute("SELECT previous FROM node_command_meta WHERE seq=?", (seq,)).fetchone()
        assert json.loads(prev) == {"lines": {"a-cam": [GATE]}}
    finally:
        db.close()
    assert push(admin, {"lines": {"a-cam": []}}, 200)
    assert push(admin, {"lines": {"nobody": [GATE]}}, 422)["detail"] == "unknown sensor on that node"
    assert site.client("operator").post(PUSH, json={"lines": {"a-cam": []}}, headers=H).status_code == 403


def test_a_camera_without_lines_goes_back_to_none(site):
    site.report(10, "Drive", sensor="b-cam")
    seq = push(site.client("admin"), {"lines": {"b-cam": [GATE]}}, 200)["seq"]
    db = CoreService(site.db)
    try:
        prev, = db.db.execute("SELECT previous FROM node_command_meta WHERE seq=?", (seq,)).fetchone()
        assert json.loads(prev) == {"lines": {"b-cam": []}}
    finally:
        db.close()


def test_one_name_for_a_zone_and_a_line_of_a_camera_is_refused(site):
    admin = site.client("admin")
    drive, gate = {**GATE, "name": "Drive"}, {**YARD, "name": "Gate"}
    for settings in ({"lines": {"a-cam": [drive]}}, {"zones": {"a-cam": [gate]}},
                     {"zones": {"a-cam": [gate]}, "lines": {"a-cam": [GATE]}}):
        assert push(admin, settings, 422)["detail"] == SAME_NAME
    push(admin, {"zones": {"a-cam": [gate]}, "lines": {"a-cam": [drive]}}, 200)


def test_what_is_not_certain_is_not_replaced(site):
    report(site, 5, "Drive", lines=("Gate",), count=2)  # one more line than arrived
    admin = site.client("admin")
    for settings in ({"lines": {"a-cam": [TURNED]}}, {"zones": {"a-cam": [YARD]}}):
        assert "It is not certain which zones" in push(admin, settings, 409)["detail"]
    assert all(x["uncertain"] for x in site.client("operator").get("/api/lines").json())


def test_the_summary_has_the_passages_and_only_where_there_is_a_line(site):
    client = site.client("viewer")
    cameras.update(site.core, site.now)
    site.store("vision.person.crossed_in", 30, zone="Gate")
    got = client.get("/api/summary").json()
    assert got["lines"]["Gate"]["total"]["people_in"] == 1 and got["zones"] == {}
    cov = site.client("operator").get("/api/summary").json()["coverage"]
    assert cov["lines"].keys() == {"Gate"} and cov["zones"].keys() == {"Drive"} and "lines" not in got["coverage"]
    assert "lines" not in client.get("/api/summary?source=simulated").json()


def test_real_and_simulated_visits_are_counted_without_passages(site):
    client = site.client("operator")
    paths = ("/api/summary", "/api/digest", "/api/progress")
    before = [client.get(path).json()["provenance"] for path in paths]
    for minutes in (30, 20, 10):
        site.store("vision.person.crossed_in", minutes, zone="Gate")
    assert [client.get(path).json()["provenance"] for path in paths] == before


def test_a_way_back_to_a_name_that_a_line_has_now_is_refused(site):
    """The zone "Drive" gives way to "Yard", then a line takes its name: nothing newer touches the zones."""
    admin = site.client("admin")
    seq = push(admin, {"zones": {"a-cam": [YARD]}}, 200)["seq"]
    db = CoreService(site.db)
    try:
        db.db.execute("UPDATE node_commands SET state='applied'")
        db.db.commit()
        report(site, 2, "Yard", lines=("Drive",))
        r = admin.post(PUSH + "/revert", json={"seq": seq}, headers=H)
        assert r.status_code == 409 and r.json()["detail"] == SAME_NAME
        report(site, 1, "Yard", lines=("Gate",))
        assert admin.post(PUSH + "/revert", json={"seq": seq}, headers=H).status_code == 200
        again = admin.post(PUSH + "/revert", json={"seq": seq}, headers=H)
        assert again.status_code == 409 and "already reverted" in again.json()["detail"]
    finally:
        db.close()


@pytest.mark.parametrize("hidden_on", ["a-cam", "b-cam"])
def test_a_viewer_cannot_tell_from_a_deletion_whether_a_hidden_zone_had_something(tmp_path, monkeypatch, hidden_on):
    """The line "Gate" is shown. A zone "Gate" was there before, on this camera or another one. On two sites that differ
    only in a car in that zone, everybody forgets "Gate": what a viewer reads must be the same."""
    from test_api_tokens import make, reader
    now = datetime.now(timezone.utc)
    stop_clock(monkeypatch, now)

    def answers(car):
        (tmp_path / str(car)).mkdir()
        s = Site(tmp_path / str(car), now)
        try:
            zones = {"a-cam": ["Porch"], "b-cam": ["Yard"]}
            for minutes in range(2000, 0, -60):
                for sensor, names in zones.items():
                    old = minutes > 1700 and sensor == hidden_on
                    report(s, minutes, *names, *(["Gate"] if old else []), sensor=sensor,
                           lines=("Gate",) if sensor == "a-cam" and not old and minutes < 1700 else ())
            for minutes in range(2000, 0, -4):
                for sensor in zones:
                    s.ok(minutes, sensor=sensor)
            s.status(3)
            s.visit(500, "Porch", "t1")
            s.store("vision.person.crossed_in", 400, zone="Gate")
            if car:
                s.visit(1800, "Gate", "t2", sensor=hidden_on)
            cameras.update(s.core, s.now)
            n = forget_count(s.core, zone="Gate")["count"]
            assert n == (3 if car else 1) and forget(s.core, s.now, "a", expect=n, zone="Gate") == n
            admin, days = s.client("admin"), f"since={s.ago(days=2):%Y-%m-%d}&until={s.ago(days=-1):%Y-%m-%d}"
            readers = [s.client("viewer"), *(reader(s, make(admin, name, view="viewer", events=events).token)
                                             for name, events in (("few", False), ("all", True)))]
            out = []
            for path in ("/api/summary", "/api/digest", "/api/progress", f"/api/report?{days}",
                         f"/api/history?{days}", "/api/alerts"):
                for client in readers:
                    got = client.get(path)
                    body = got.json() if "json" in got.headers["content-type"] else {"text": got.text}
                    out.append((path, got.status_code, {k: v for k, v in body.items() if k not in (
                        "events", "next")}))  # with the ids of the events
            return out
        finally:
            s.core.close()
    with_, without = answers(True), answers(False)
    assert [(path, code) for path, code, _ in with_ if path == "/api/summary"] == [("/api/summary", 200)] * 3
    assert [a[:2] for a in with_] == [b[:2] for b in without]
    for a, b in zip(with_, without, strict=True):
        assert a == b, a[0]
    assert with_[0][2]["coverage"]["state"] == "unknown"


def test_a_viewer_gets_no_passage_at_a_line_that_is_gone(site):
    eid = site.store("vision.person.crossed_in", 30, zone="Gate")
    viewer, operator = site.client("viewer"), site.client("operator")
    assert eid in viewer.get("/api/events?limit=1000").text
    report(site, 1, "Drive")
    for path in ("/api/events?limit=1000", "/api/summary", "/api/digest", "/api/report", "/api/history"):
        got = viewer.get(path, params=None)
        assert got.status_code != 200 or ("Gate" not in got.text and eid not in got.text), path
    assert eid in operator.get("/api/events?limit=1000").text


def test_a_rule_can_name_a_line(site):
    operator, admin = site.client("operator"), site.client("admin")
    choices = operator.get("/api/alerts/choices").json()
    assert choices["zones"] == ["Drive"] and choices["lines"] == ["Gate"]
    rule = {"kind": "activity", "type": "vision.person.crossed_in", "zone": "Gate", "days": [0, 1, 2, 3, 4, 5, 6],
            "start": 0, "end": 0, "source": "all", "cooldown": 30, "enabled": True}
    made = [admin.post("/api/alerts/rules", json={**rule, "zone": z}, headers=H).status_code for z in ("Gate", "Drive")]
    assert made[0] in (200, 201) and made[1] == 422
