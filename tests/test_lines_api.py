"""Lines at the API (ADR-0038): who may read them, what a push is refused for, and what the summary says."""
import csv
import io
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from signalweave_core import cameras
from signalweave_core.privacy_surface import forget, forget_count
from signalweave_core.service import CoreService
from signalweave_events.commands import SAME_NAME

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402
from signalweave_api.auth import AuthStore  # noqa: E402
from signalweave_api.exporting import LINE_COLUMNS, REPORT_COLUMNS  # noqa: E402
from test_lines import GATE, POINTS, TURNED, YARD  # noqa: E402
from test_viewer_zones import PW, H, Site, stop_clock  # noqa: E402

PUSH = "/api/nodes/pi/settings"


@pytest.fixture
def site(tmp_path, monkeypatch):
    # noon, so that "20 minutes ago" is the same day, and no second passes between two answers that are compared
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    stop_clock(monkeypatch, now)
    s = Site(tmp_path, now)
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


def test_passages_are_no_visits_but_say_of_which_kind_they_are(site):
    client = site.client("operator")
    paths = ("/api/summary", "/api/digest", "/api/progress")
    before = [client.get(path).json()["provenance"] for path in paths]
    assert not before[0]["mixed"]
    for minutes in (30, 20):
        site.store("vision.person.crossed_in", minutes, zone="Gate")
        site.store("vision.person.crossed_in", minutes, zone="Gate", simulated=True)
    summary, *rest = [client.get(path).json()["provenance"] for path in paths]
    assert summary == {**before[0], "passages": {"real": 2, "simulated": 2}, "mixed": True}  # nor is one taken for real
    assert rest == before[1:]  # they show no passage
    real, made_up = (client.get(f"/api/summary?source={s}").json()["lines"]["Gate"]["total"]["people_in"]
                     for s in ("real", "simulated"))
    assert (real, made_up) == (2, 2)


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


def test_which_cameras_can_count_at_a_line(site):
    def can():
        return {c["sensor_id"]: c["can"] for c in site.client("operator").get("/api/lines/cameras").json()}
    site.report(10, "Drive", sensor="b-cam")  # its node says nothing of lines
    report(site, 10, "Yard", sensor="c-cam", count=0)
    site.store("sensor.adapter", 10, sensor="d-cam", adapter="motion", synthetic=False, vision_events=True,
               vehicle_events=False, version="1", requires_hardware=True, timestamp_precision_ms=1.0)
    site.store("sensor.adapter", 10, sensor="rf", adapter="sdr", synthetic=False, vision_events=False,
               vehicle_events=False, version="1", requires_hardware=True, timestamp_precision_ms=1.0)
    assert can() == {"a-cam": "yes", "b-cam": "older", "c-cam": "yes", "d-cam": "motion"}
    assert site.client("viewer").get("/api/lines/cameras").status_code == 403
    assert [x["line"] for x in site.client("operator").get("/api/lines").json()] == ["Gate"]  # none of "no lines"
    site.report(1, "Drive")  # the node was put back to an older version: what it said before does not count
    assert can()["a-cam"] == "older"


def test_no_lines_said_is_the_same_as_nothing_said(site):
    """After an update a camera without lines says so for the first time: its zones stay certain and can be changed."""
    site.report(5, "Drive", sensor="b-cam")
    report(site, 5, "Drive", sensor="b-cam", count=0)
    assert not any("uncertain" in z for z in site.client("operator").get("/api/zones").json())
    push(site.client("admin"), {"zones": {"b-cam": [YARD]}}, 200)


def rows_of(client, days, by="day"):
    got = client.get(f"/api/report?by={by}&{days}")
    assert got.status_code == 200, got.text
    return list(csv.DictReader(io.StringIO(got.text)))


def test_the_report_has_rows_for_lines_and_leaves_the_others_as_they_were(site):
    cameras.update(site.core, site.now)
    client, days = site.client("operator"), f"since={site.now:%Y-%m-%d}&until={site.ago(days=-1):%Y-%m-%d}"
    before = rows_of(client, days)
    for _ in range(2):
        site.store("vision.person.crossed_in", 0.1, zone="Gate")
    site.store("vision.vehicle.crossed_out", 0.1, zone="Gate")
    rows = rows_of(client, days)
    old = [{k: v for k, v in row.items() if k != "made_utc"} for row in before if row["area"] != "line"]
    assert [{k: v for k, v in row.items() if k != "made_utc"} for row in rows if row["area"] != "line"] == old
    assert old and all(row[column] == "" for row in old for column in LINE_COLUMNS)
    line, = (row for row in rows if row["area"] == "line")
    assert tuple(line) == REPORT_COLUMNS + LINE_COLUMNS and line["zone"] == "Gate"
    assert [line[k] for k in ("vehicles", "people", "animals", "packages")] == [""] * 4
    assert [line[k] for k in LINE_COLUMNS] == ["2", "0", "0", "1", "0", "0"]
    assert float(line["some_s"]) > 0 and line["figures"] == "all"
    week, = (row for row in rows_of(client, days, "week") if row["area"] == "line")
    assert week["people_in"] == "2"


def test_a_report_without_a_line_is_as_it_was(tmp_path):
    s = Site(tmp_path)
    try:
        report(s, 20, "Drive", count=0)
        s.status(3)
        cameras.update(s.core, s.now)
        text = s.client("operator").get(f"/api/report?since={s.now:%Y-%m-%d}&until={s.ago(days=-1):%Y-%m-%d}").text
        assert text.splitlines()[0].lstrip("\ufeff").split(",") == list(REPORT_COLUMNS)
    finally:
        s.core.close()


def test_a_line_that_nobody_watched_has_no_number(site):
    cameras.update(site.core, site.now)
    client = site.client("operator")
    first = f"{site.ago(days=3):%Y-%m-%d}"
    row, *_ = (r for r in rows_of(client, f"since={first}&until={site.ago(days=-1):%Y-%m-%d}") if r["area"] == "line")
    assert [row[k] for k in LINE_COLUMNS] == [""] * 6 and row["some_s"] in ("0", "0.0")
    today = client.get("/api/summary?days=1").json()["lines"]["Gate"]["watched_today"]
    assert today.keys() == {"state", "length_s", "watched_s", "not_watched_s", "unknown_s", "some_s"}
    assert "watched_today" not in json.dumps(site.client("viewer").get("/api/summary").json())


def test_a_viewer_cannot_tell_whether_a_line_that_is_not_shown_had_passages(tmp_path, monkeypatch):
    """Two sites that differ only in passages at a line that no camera has any more."""
    from test_api_tokens import make, reader
    now = datetime.now(timezone.utc)
    stop_clock(monkeypatch, now)

    def answers(passed):
        (tmp_path / str(passed)).mkdir()
        s = Site(tmp_path / str(passed), now)
        try:
            for minutes in range(2000, 0, -60):
                report(s, minutes, "Porch", lines=("Gate", "Old") if minutes > 1000 else ("Gate",))
            for minutes in range(2000, 0, -4):
                s.ok(minutes)
            s.status(3)
            s.store("vision.person.crossed_in", 400, zone="Gate")
            for minutes in (1500, 1400) if passed else ():
                s.store("vision.person.crossed_out", minutes, zone="Old")
            cameras.update(s.core, s.now)
            days = f"since={s.ago(days=2):%Y-%m-%d}&until={s.ago(days=-1):%Y-%m-%d}"
            admin = s.client("admin")
            readers = [s.client("viewer"), reader(s, make(admin, "few", view="viewer", events=False).token)]
            seen = [c.get(path) for path in ("/api/summary?days=1", "/api/summary", f"/api/report?{days}",
                                             f"/api/report?by=week&{days}") for c in readers]
            assert "Old" in s.client("operator").get(f"/api/report?{days}").text
            return [(r.status_code, r.text) for r in seen]
        finally:
            s.core.close()
    with_, without = answers(True), answers(False)
    assert with_ == without and "Old" not in str(with_)
    assert "line" in with_[4][1] and ",Gate," in with_[4][1]


def test_the_row_of_a_line_has_the_changes_of_that_line_only(site):
    for minutes in (190, 100):
        site.report(minutes, "Yard", sensor="b-cam")
    for minutes in range(200, 0, -4):
        site.ok(minutes, sensor="b-cam")
    site.report(6, "Yard", "Side", sensor="b-cam")  # a zone of the name that the line gets on the other camera
    report(site, 5, "Drive", lines=("Gate", "Side"))
    cameras.update(site.core, site.now)
    days = f"since={site.ago(days=1):%Y-%m-%d}&until={site.ago(days=-1):%Y-%m-%d}"
    rows, last = rows_of(site.client("operator"), days), f"{site.ago(minutes=5):%Y-%m-%d}"
    changes = {(r["area"], r["zone"]): r["setup_changes"] for r in rows if r["period"] == last and r["area"] != "site"}
    assert changes["line", "Side"] == "line_added" and changes["zone", "Side"] == "zone_added"
    assert changes["line", "Gate"] == ""


def drawn_from(settings, **started):
    return {**settings, "started_from": started}


SIDE = {"name": "Side", "points": [[0.1, 0.2], [0.9, 0.2]]}


def test_what_somebody_else_drew_meanwhile_is_not_taken_away(site):
    """The editor was opened with the line Gate. Then the camera got Side as well, and Drive became Yard."""
    admin = site.client("admin")
    zones = [{"name": z["zone"], "polygon": z["polygon"]} for z in site.client("operator").get("/api/zones").json()]
    line, zone = {"lines": {"a-cam": [TURNED]}}, {"zones": {"a-cam": [{**zones[0], "name": "Porch"}]}}
    site.report(2, "Yard")
    for name, points in ((None, None), ("Gate", POINTS), ("Side", [0.1, 0.2, 0.9, 0.2])):
        site.store("sensor.lines", 2, zone=name, **({"points": points} if name else {"count": 2}))
    for settings, started in ((line, {"lines": {"a-cam": [GATE]}}), (zone, {"zones": {"a-cam": zones}})):
        answer = push(admin, drawn_from(settings, **started), 409)["detail"]
        assert "were changed after you opened them, so nothing was sent" in answer
    assert admin.get("/api/commands").json() == []
    push(admin, drawn_from({"lines": {"a-cam": [TURNED, SIDE]}}, lines={"a-cam": [SIDE, GATE]}), 200)
    push(admin, zone, 200)  # a client that does not say what it started from replaces what there is, as before


def test_a_change_that_still_waits_is_not_undone_by_somebody_else(site):
    admin = site.client("admin")
    AuthStore(site.auth).set_user("second", PW, "admin")
    other = TestClient(site.app, base_url="http://localhost")
    assert other.post("/api/login", json={"username": "second", "password": PW}, headers=H).status_code == 200
    both, begun = {"lines": {"a-cam": [GATE, SIDE]}}, {"a-cam": [GATE]}
    push(admin, drawn_from(both, lines=begun), 200)
    turned = {"lines": {"a-cam": [TURNED]}}
    assert "still waits" in push(other, drawn_from(turned, lines=begun), 409)["detail"]
    push(other, drawn_from({"zones": {"a-cam": [YARD]}}, zones={"a-cam": [
        {"name": z["zone"], "polygon": z["polygon"]} for z in admin.get("/api/zones").json()]}), 200)  # not the lines
    push(admin, drawn_from(turned, lines=both["lines"]), 200)  # goes on from what the same person sent
    push(admin, drawn_from(both, lines=begun), 200)  # or begins anew: no answer has come yet


@pytest.mark.parametrize("started", [[], {"adapters": {}}, {"lines": []}, {"lines": {"b-cam": []}},
                                     {"zones": {"a-cam": []}}, {"lines": {"a-cam": {}}}, {"lines": {"a-cam": ["x"]}},
                                     {"lines": {"a-cam": [{"name": ["x"]}]}}])
def test_what_a_change_started_from_is_of_that_change(site, started):
    push(site.client("admin"), {"lines": {"a-cam": [TURNED]}, "started_from": started}, 422)


def test_a_line_that_was_renamed_is_marked_as_gone_and_that_of_a_silent_camera_is_not(site):
    cameras.update(site.core, site.now)
    client = site.client("operator")
    assert "gone" not in client.get("/api/summary?days=1").json()["lines"]["Gate"]
    report(site, 2, "Drive", lines=("Door",))
    site.ok(1)
    cameras.update(site.core, site.now)
    lines = client.get("/api/summary?days=1").json()["lines"]
    assert {name: line.get("gone") for name, line in lines.items()} == {"Gate": True, "Door": None}
    assert "gone" not in json.dumps(site.client("viewer").get("/api/summary?days=1").json().get("lines", {}))


def test_the_report_tells_a_viewer_of_the_view_of_a_line_by_the_hour(tmp_path, monkeypatch):
    """It was too dark until 18:12. A day of Kathmandu begins at 18:15, so what it tells comes from the rounding."""
    now = datetime.now(timezone.utc).replace(hour=20, minute=0, second=0, microsecond=0) - timedelta(days=1)
    stop_clock(monkeypatch, now)
    s = Site(tmp_path, now)
    try:
        for minutes in range(600, 0, -60):
            report(s, minutes, "Drive", lines=("Gate",))
        for minutes in range(600, 0, -4):
            s.ok(minutes)
        for minutes in range(210, 108, -15):
            s.store("sensor.view", minutes, view="dark", for_s=0)
        s.store("sensor.view", 108, view="ok", for_s=0)
        s.status(3)
        cameras.update(s.core, s.now)
        day = now.astimezone(ZoneInfo("Asia/Kathmandu")).date()
        rows = rows_of(s.client("viewer"), f"since={day}&until={day + timedelta(days=1)}&tz=Asia/Kathmandu")
        assert {(r["area"], r["zone"]): r["view_notes"] for r in rows} == {
            ("site", ""): "dark", ("zone", "Drive"): "dark", ("line", "Gate"): "dark"}
    finally:
        s.core.close()
