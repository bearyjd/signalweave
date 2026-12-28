"""Lines at the API (ADR-0038): who may read them, what a push is refused for, and what the summary says."""
import csv
import hashlib
import io
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from signalweave_core import cameras
from signalweave_core.alertrules import AlertRules
from signalweave_core.mqtt_ingest import publish_commands
from signalweave_core.privacy_surface import forget, forget_count
from signalweave_core.service import CoreService, sort_key
from signalweave_events import format_ts
from signalweave_events.commands import SAME_NAME

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402
from signalweave_api.app import create_app  # noqa: E402
from signalweave_api.auth import AuthStore  # noqa: E402
from signalweave_api.exporting import LINE_COLUMNS, REPORT_COLUMNS  # noqa: E402
from test_lines import GATE, POINTS, TURNED, YARD  # noqa: E402
from test_viewer_zones import PW, SQUARE, H, Site, stop_clock  # noqa: E402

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
    assert tuple(line) == (*REPORT_COLUMNS, *LINE_COLUMNS, "node_losses") and line["zone"] == "Gate"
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
        assert text.splitlines()[0].lstrip("\ufeff").split(",") == [*REPORT_COLUMNS, "node_losses"]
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


SIDE = {"name": "Side", "points": [[0.1, 0.2], [0.9, 0.2]]}
DRIVE = {"name": "Drive", "polygon": [SQUARE[i:i + 2] for i in range(0, len(SQUARE), 2)]}


def drawn(client, sensor="a-cam", node="pi"):
    r = client.get("/api/zones/drawn", params={"node": node, "sensor": sensor})
    assert r.status_code == 200, r.text
    return r.json()


def drawn_from(settings, stamps):
    """The change as the editor sends it: with a stamp for each kind in it."""
    return {**settings, "started_from": {k: {s: stamps[k] for s in of} for k, of in settings.items()}}


def second(site):
    AuthStore(site.auth).set_user("second", PW, "admin")
    other = TestClient(site.app, base_url="http://localhost")
    assert other.post("/api/login", json={"username": "second", "password": PW}, headers=H).status_code == 200
    return other


def test_what_somebody_else_drew_meanwhile_is_not_taken_away(site):
    """The editor was opened with the line Gate. Then the camera got Side as well, and Drive became Yard."""
    admin = site.client("admin")
    opened = drawn(admin)
    assert (opened["zones"], opened["lines"], opened["unknown"], opened["sent"]) == ([DRIVE], [GATE], {}, [])
    line, zone = {"lines": {"a-cam": [TURNED]}}, {"zones": {"a-cam": [{**DRIVE, "name": "Porch"}]}}
    site.report(2, "Yard")
    for name, points in ((None, None), ("Gate", POINTS), ("Side", [0.1, 0.2, 0.9, 0.2])):
        site.store("sensor.lines", 2, zone=name, **({"points": points} if name else {"count": 2}))
    site.ok(1)
    for settings in (line, zone):
        answer = push(admin, drawn_from(settings, opened["stamps"]), 409)["detail"]
        assert "were changed after you opened them, so nothing was sent" in answer
    assert admin.get("/api/commands").json() == []
    push(admin, drawn_from({"lines": {"a-cam": [TURNED, SIDE]}}, drawn(admin)["stamps"]), 200)
    push(admin, zone, 200)  # a client that does not say what it started from replaces what there is, as before


def test_a_change_without_an_answer_is_not_undone(site):
    """By nobody: not by another admin, and not from a second window of the same one."""
    admin, other = site.client("admin"), second(site)
    begun = drawn(admin)["stamps"]
    assert begun == drawn(other)["stamps"] == drawn(site.client("operator"))["stamps"]
    both, turned = {"lines": {"a-cam": [GATE, SIDE]}}, {"lines": {"a-cam": [TURNED]}}
    sent = push(admin, drawn_from(both, begun), 200)["stamps"]
    assert "Somebody else's change of the lines" in push(other, drawn_from(turned, begun), 409)["detail"]
    push(other, drawn_from({"zones": {"a-cam": [YARD]}}, begun), 200)  # not the lines
    push(admin, drawn_from(turned, begun), 409)  # the second window
    opened = drawn(admin)  # begun anew: with what was sent, not with what it would undo
    assert (opened["lines"], opened["sent"], opened["stamps"]) == (both["lines"]["a-cam"], ["lines"],
                                                                   {"lines": sent["lines"]["a-cam"]})
    assert opened["unknown"] == {"zones": "waiting"}
    push(admin, drawn_from(turned, opened["stamps"]), 200)  # the open editor goes on from what it sent


@pytest.mark.parametrize("started", [None, [], {}, {"adapters": {}}, {"lines": {}}, {"lines": []},
                                     {"lines": {"a-cam": 1}}, {"lines": {"b-cam": "x"}}, {"zones": {"a-cam": "x"}},
                                     {"lines": {"a-cam": None}},
                                     {"lines": {"a-cam": "x", "b-cam": "x"}}, {"lines": {"a-cam": "x"}, "zones": {}}])
def test_a_stamp_is_needed_for_all_that_is_changed_and_for_nothing_else(site, started):
    want = 200 if started is None else 422  # none at all is a client from before there were stamps
    push(site.client("admin"), {"lines": {"a-cam": [TURNED]}, "started_from": started}, want)
    both = {"lines": {"a-cam": [TURNED]}, "zones": {"a-cam": [DRIVE]}}
    push(site.client("admin"), {**both, "started_from": {"lines": {"a-cam": "x"}}}, 422)
    push(site.client("admin"), {**both, "started_from": {"lines": {"a-cam": "x"}, "zones": {"a-cam": "x"}}}, 409)


def test_the_largest_change_that_is_allowed_can_be_sent_with_its_stamps(site):
    """16 zones of 32 corners, drawn and changed."""
    def zones(low):
        return [{"name": f"Zone number {n}", "polygon": [[round(low + n / 100 + i / 1000, 3), round(0.9 - i / 77, 3)]
                                                        for i in range(32)]} for n in range(16)]
    admin = site.client("admin")
    push(admin, {"zones": {"a-cam": zones(0.1)}}, 200)
    opened = drawn(admin)
    assert opened["sent"] == ["zones"] and len(opened["zones"]) == 16
    push(admin, drawn_from({"zones": {"a-cam": zones(0.2)}}, opened["stamps"]), 200)


def queued(site, who, minutes, answer=None, sent=0):
    """A change of both kinds, given `minutes` ago: Yard and Side. `sent`: how many minutes ago core sent it
    (0: at once, None: never)."""
    seq = site.core.queue_command("pi", {"zones": {"a-cam": [YARD]}, "lines": {"a-cam": [SIDE]}},
                                  site.ago(minutes=minutes), who)
    if sent is not None:
        site.core.mark_published("pi", seq, site.ago(minutes=sent or minutes))
    if answer:
        site.core.fail_command("pi", seq, "test", site.now)
    return seq


def in_front(site, *minutes, answered=False):
    """Changes of another camera, each given so many minutes ago, that the next one has to wait for."""
    for m in minutes:
        seq = site.core.queue_command("pi", {"zones": {"b-cam": [YARD]}}, site.ago(minutes=m), "third")
        if answered:
            site.later.append(lambda seq=seq: site.core.fail_command("pi", seq, "test", site.now))


def both(s, minutes, **kw):
    report(s, minutes, "Drive", lines=("Gate",), **kw)


def cut_off(s):
    report(s, 80, "Drive", "Porch", lines=("Gate", "Side"))
    s.ok(70)
    report(s, 0, "Drive", lines=("Gate",), count=2)


# what was done to the camera, then for zones and for lines: what is shown, and why no change can start from it
STATES = {
    "never reported": (lambda s: None, None, None),
    "new, with none": (lambda s: report(s, 0, count=0), ([], None), ([], None)),
    "new, too old for lines": (lambda s: report(s, 0), ([], None), ([], "unsaid")),
    "has some": (lambda s: both(s, 0), (["Drive"], None), (["Gate"], None)),
    "zones only, too old for lines": (lambda s: report(s, 0, "Drive"), (["Drive"], None), ([], "unsaid")),
    "silent for 90 minutes": (lambda s: both(s, 90), (["Drive"], None), (["Gate"], None)),
    "silent for 3 hours": (lambda s: both(s, 180), ([], "silent"), ([], "silent")),
    "silent for 3 hours, had none": (lambda s: report(s, 180, count=0), ([], "silent"), ([], "silent")),
    "silent for 3 days": (lambda s: both(s, 3 * 1440), ([], "silent"), ([], "silent")),
    "silent for 20 days": (lambda s: both(s, 20 * 1440), ([], "silent"), ([], "silent")),
    "silent, and the node is not": (lambda s: (both(s, 180), s.status(1), s.ok(1)), ([], "silent"), ([], "silent")),
    "back after 3 hours": (lambda s: (both(s, 180), both(s, 0)), (["Drive"], None), (["Gate"], None)),
    "a report that was cut off": (cut_off, None, None),
    "own change waits": (lambda s: (both(s, 20), queued(s, "admin", 5)), (["Yard"], None), (["Side"], None)),
    "own change waits, camera silent": (lambda s: (both(s, 180), queued(s, "admin", 5)),
                                        ([], "silent"), ([], "silent")),
    "another's change waits": (lambda s: (both(s, 20), queued(s, "second", 5)),
                               (["Drive"], "waiting"), (["Gate"], "waiting")),
    "own, then another's": (lambda s: (both(s, 20), queued(s, "admin", 6), queued(s, "second", 5)),
                            (["Yard"], "waiting"), (["Side"], "waiting")),
    "own change refused": (lambda s: (both(s, 20), queued(s, "admin", 5, "no")), (["Drive"], None), (["Gate"], None)),
    "another's refused": (lambda s: (both(s, 20), queued(s, "second", 5, "no")), (["Drive"], None), (["Gate"], None)),
    "own ran out, no report since": (lambda s: (both(s, 100), queued(s, "admin", 80)),
                                     (["Yard"], None), (["Side"], None)),
    "another's ran out, no report since": (lambda s: (both(s, 100), queued(s, "second", 80)),
                                           (["Drive"], "waiting"), (["Gate"], "waiting")),
    "another's ran out, reported since": (lambda s: (both(s, 100), queued(s, "second", 80), both(s, 10)),
                                          (["Drive"], None), (["Gate"], None)),
    # it was given before the last report and sent after it: the front one was answered 65 minutes ago
    "another's waited, was sent and ran out": (
        lambda s: (in_front(s, 111, answered=True), queued(s, "second", 110, sent=65), both(s, 100)),
        (["Drive"], "waiting"), (["Gate"], "waiting")),
    "own waited, was sent and ran out": (
        lambda s: (in_front(s, 111, answered=True), queued(s, "admin", 110, sent=65), both(s, 100)),
        (["Yard"], None), (["Side"], None)),
    "another's was sent, reported while it ran": (
        lambda s: (in_front(s, 111, answered=True), queued(s, "second", 110, sent=65), both(s, 30)),
        (["Drive"], "waiting"), (["Gate"], "waiting")),
    "another's waited and ran out, reported since": (
        lambda s: (in_front(s, 111, answered=True), queued(s, "second", 110, sent=65), both(s, 2)),
        (["Drive"], None), (["Gate"], None)),
    "another's waits behind one that ran out": (
        lambda s: (both(s, 100), in_front(s, 90), queued(s, "second", 85, sent=None)),
        (["Drive"], "waiting"), (["Gate"], "waiting")),
    "own waits behind one that ran out": (
        lambda s: (both(s, 100), in_front(s, 90), queued(s, "admin", 85, sent=None)),
        (["Yard"], None), (["Side"], None)),
    "another's was never sent and ran out": (
        lambda s: (both(s, 115), in_front(s, 130), queued(s, "second", 125, sent=None)),
        (["Drive"], None), (["Gate"], None)),
    "own was never sent and ran out": (
        lambda s: (both(s, 115), in_front(s, 130), queued(s, "admin", 125, sent=None)),
        (["Drive"], None), (["Gate"], None)),
}


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("state", STATES)
def test_the_editor_starts_only_from_what_is_known(tmp_path, monkeypatch, state, closed, restarted):
    """Every state of a camera: what the editor is given, and that a change is taken only from a stamp of it. "None" is
    never said of a camera of which it is not known. `closed`: core has gone over its commands, as it does every few
    seconds, and closed those that ran out."""
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    stop_clock(monkeypatch, now)
    s = Site(tmp_path, now)
    s.store("sensor.adapter", 30 * 1440, adapter="yolo", synthetic=False, vision_events=True, sensor="b-cam")
    s.status(200)
    setup, *wanted = STATES[state]
    s.later = []
    setup(s)
    for answer in s.later:
        answer()
    if closed:
        s.core.due_commands(now)
        assert not s.core.db.execute("SELECT 1 FROM node_commands WHERE state='pending' AND expires<=?",
                                     (sort_key(format_ts(now)),)).fetchall()
    admin, new = s.client("admin"), {"zones": {**YARD, "name": "Porch"}, "lines": {**SIDE, "name": "Door"}}
    if state == "never reported":
        for node, sensor in (("pi", "a-cam"), ("nobody", "b-cam")):
            assert admin.get("/api/zones/drawn", params={"node": node, "sensor": sensor}).status_code == 404
        for kind in new:
            push(admin, drawn_from({kind: {"a-cam": [new[kind]]}}, {kind: stamp_of_none(kind)}), 422)
        s.core.close()
        return
    opened = drawn(admin)
    if restarted:
        s.core.close()
        s.core = CoreService(s.db)
        s.app = create_app(s.db, s.auth, secure_cookie=False, tz_name="UTC")
        admin = s.client("admin")
        assert drawn(admin) == opened
    for kind, want in zip(("zones", "lines"), wanted, strict=True):
        shown, why = want or (None, "uncertain")
        assert opened["unknown"].get(kind) == why and (kind in opened["stamps"]) == (why is None)
        assert shown is None or [x["name"] for x in opened[kind]] == shown
        change = {kind: {"a-cam": [new[kind]]}}
        for guess in ("", stamp_of_none(kind)) if why else ("",):
            push(admin, drawn_from(change, {kind: guess}), 409)
        if why is None:
            push(admin, drawn_from(change, opened["stamps"]), 200)
    s.core.close()


def stamp_of_none(kind):
    """The stamp of a-cam with nothing drawn, as a camera with none gets it."""
    return stamp_of(kind, [])


def stamp_of(kind, shapes):
    points = {"zones": "polygon", "lines": "points"}[kind]
    said = json.dumps(["pi", "a-cam", kind, sorted([x["name"], x[points]] for x in shapes)]).encode()
    return hashlib.sha256(said).hexdigest()[:32]


def test_stamps_are_of_the_shapes_and_not_of_how_they_are_written(site):
    """The same after the camera reports it, in another order and as whole numbers, and another one for each camera."""
    admin = site.client("admin")
    lines = [{"name": "Side", "points": [[0, 0.20004], [1, 0.2]]}, GATE]
    sent = push(admin, {"lines": {"a-cam": lines}}, 200)
    site.core.db.execute("UPDATE node_commands SET state='applied' WHERE seq=?", (sent["seq"],))
    site.core.db.commit()
    site.report(1, "Drive")
    site.store("sensor.lines", 1, count=2)
    for name, points in (("Gate", POINTS), ("Side", [0.0, 0.2, 1.0, 0.2])):
        site.store("sensor.lines", 1, zone=name, points=points)
    site.ok(0)
    assert drawn(admin)["stamps"]["lines"] == sent["stamps"]["lines"]["a-cam"]
    report(site, 0, "Drive", lines=("Gate",), sensor="b-cam")
    assert drawn(admin, "b-cam")["stamps"]["zones"] != drawn(admin)["stamps"]["zones"]


def test_lines_of_a_silent_camera_are_not_put_back_as_none(tmp_path, monkeypatch):
    """A change without stamps is still taken then, but it has no way back: what it replaced is not known."""
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    stop_clock(monkeypatch, now)
    s = Site(tmp_path, now)
    both(s, 180)
    seq = push(s.client("admin"), {"lines": {"a-cam": [SIDE]}}, 200)["seq"]
    [command] = [c for c in s.client("admin").get("/api/commands").json() if c["seq"] == seq]
    assert command["revertable"] is False and command["no_previous"] is True, command
    assert s.core.db.execute("SELECT previous FROM node_command_meta WHERE seq=?", (seq,)).fetchone() in (None, (None,))
    s.core.close()


def running(site, tmp_path, since, until):
    """Core goes over its commands and sends what is due, every minute, as it does while it runs."""
    (tmp_path / "pi.key").write_text("k" * 64)
    for minutes in range(since, until - 1, -1):
        publish_commands(site.core, tmp_path, lambda topic, body: None, site.ago(minutes=minutes))


def answered(site, seq, result="applied"):
    site.store("node.command", 0, sensor="pi-supervisor", seq=seq, result=result)


@pytest.fixture
def bare(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    stop_clock(monkeypatch, now)
    s = Site(tmp_path, now)
    s.status(200)
    yield s
    s.core.close()


def test_a_change_that_ran_out_is_not_taken_for_undone_while_its_report_is_on_its_way(bare, tmp_path):
    admin, change = bare.client("admin"), {"lines": {"a-cam": [TURNED]}}
    for minutes in (240, 180, 120, 75):
        both(bare, minutes)
    seq = bare.core.queue_command("pi", {"lines": {"a-cam": [GATE, SIDE]}}, bare.ago(minutes=70), "second")
    running(bare, tmp_path, 70, 1)
    old = {"lines": stamp_of("lines", [GATE])}
    assert bare.core.commands()[0]["state"] == "expired" and drawn(admin)["unknown"] == {"lines": "waiting"}
    push(admin, drawn_from(change, old), 409)
    both(bare, 30, arrived=1)  # out of the node's store: what it did later can be behind it
    assert drawn(admin)["unknown"] == {"lines": "waiting"}
    push(admin, drawn_from(change, old), 409)
    bare.report(0, "Drive")
    for name, points in ((None, None), ("Gate", POINTS), ("Side", [0.1, 0.2, 0.9, 0.2])):
        bare.store("sensor.lines", 0, zone=name, **({"points": points} if name else {"count": 2}))
    answered(bare, seq)
    opened = drawn(admin)
    assert opened["unknown"] == {} and [x["name"] for x in opened["lines"]] == ["Gate", "Side"]
    push(admin, drawn_from(change, old), 409)
    push(admin, drawn_from(change, opened["stamps"]), 200)


# (when the report was made by the node's clock, when it came), in minutes ago; the change ran out 20 minutes ago
@pytest.mark.parametrize("made,came,free", [
    (30, 30, False), (21, 21, False), (20, 20, True), (19, 19, True), (1, 1, True),
    (30, 1, False),  # late
    (17, 22, False),  # the clock is 5 minutes ahead: it may be put back, and the change is good again
    (22, 17, False),  # 5 minutes behind: for the node the change is still good
    (19, 14, True)])
def test_only_a_report_made_after_a_change_ran_out_settles_it(bare, tmp_path, made, came, free):
    both(bare, 100)
    bare.core.queue_command("pi", {"zones": {"a-cam": [YARD]}}, bare.ago(minutes=80, seconds=1), "second")
    running(bare, tmp_path, 80, 0)
    both(bare, made, arrived=came)
    told = bare.core.unanswered_changes("pi", bare.now, AlertRules(bare.core).heard_lately(bare.now)["pi", "a-cam"][0])
    assert (told == []) == free
    if not free:
        assert drawn(bare.client("admin"))["unknown"].get("zones") in ("waiting", "uncertain")


@pytest.mark.parametrize("sent", [False, True])
@pytest.mark.parametrize("off", ["a-cam", "b-cam"])
def test_a_change_that_a_switch_off_took_the_place_of_can_have_been_carried_out(bare, tmp_path, off, sent):
    """The same camera: nothing is left of the change. Another one: the rest gets a new number."""
    core = bare.core
    both(bare, 95)
    at = dict(node="pi", now=bare.now)
    seq = core.queue_command("pi", {"lines": {"a-cam": [SIDE]}}, bare.ago(minutes=90), "second")
    if sent:
        running(bare, tmp_path, 90, 85)
    core.queue_command("pi", {"adapters": {off: {"enabled": False}}}, bare.ago(minutes=84), "admin")
    state = core.db.execute("SELECT state, reason FROM node_commands WHERE seq=?", (seq,)).fetchone()
    assert tuple(state) == ("expired", "replaced")
    running(bare, tmp_path, 84, 1)
    # what is left of the change to the other camera ran out while it waited for the answer to the switch-off
    told = core.unanswered_changes(since=bare.ago(minutes=95), **at)
    lines = [who for who, said in told if "lines" in said]
    assert set(lines) == ({"second"} if sent else set())
    if sent:
        assert drawn(bare.client("admin"))["unknown"] == {"lines": "waiting"}
    assert not core.unanswered_changes(since=bare.now, **at)


def test_to_the_second_when_a_change_is_settled(bare):
    core, at = bare.core, dict(node="pi", now=bare.now)
    seq = core.queue_command("pi", {"lines": {"a-cam": [SIDE]}}, bare.ago(minutes=60), "second")
    assert core.unanswered_changes(since=bare.ago(minutes=90), **at) == []  # it ran out now and was never sent
    core.db.execute("UPDATE node_commands SET published_at=issued WHERE seq=?", (seq,))
    core.db.commit()
    assert core.unanswered_changes(since=bare.now, **at)  # in its last second it is still good for the node
    assert core.unanswered_changes(since=bare.now + timedelta(seconds=1), **at) == []


@pytest.mark.parametrize("how", ["applied", "rejected", "refused by core"])
def test_the_answer_to_what_was_left_settles_the_first_one_too(bare, tmp_path, how):
    core = bare.core
    core.queue_command("pi", {"lines": {"a-cam": [SIDE]}}, bare.ago(minutes=20), "second")
    running(bare, tmp_path, 20, 18)
    off = core.queue_command("pi", {"adapters": {"b-cam": {"enabled": False}}}, bare.ago(minutes=17), "admin")
    running(bare, tmp_path, 17, 1)

    def told():
        return [said for _, said in core.unanswered_changes("pi", bare.now, bare.ago(minutes=30)) if "lines" in said]
    assert len(told()) == 2
    answered(bare, off)
    copy = max(c["seq"] for c in core.commands())
    if how == "refused by core":  # before it was sent: that says nothing of the first one
        core.fail_command("pi", copy, "no_key", bare.now)
        assert len(told()) == 1
        return
    running(bare, tmp_path, 0, 0)
    answered(bare, copy, how)
    assert told() == []


@pytest.mark.parametrize("copy", [False, True])
@pytest.mark.parametrize("reason", ["no_key", "too_large"])
def test_core_giving_up_is_no_answer_of_the_node(bare, tmp_path, reason, copy):
    """The key of the node was taken away after the change was sent: the node may have carried it out."""
    core = bare.core
    seq = core.queue_command("pi", {"lines": {"a-cam": [SIDE]}}, bare.ago(minutes=80), "second")
    running(bare, tmp_path, 80, 78)
    if copy:  # what was left of it was sent under a new number too
        off = core.queue_command("pi", {"adapters": {"b-cam": {"enabled": False}}}, bare.ago(minutes=77), "admin")
        running(bare, tmp_path, 77, 76)
        answered(bare, off)
        running(bare, tmp_path, 75, 74)
        seq = max(c["seq"] for c in core.commands())
        assert seq > off and core.db.execute("SELECT published_at FROM node_commands WHERE seq=?", (seq,)).fetchone()[0]
    core.fail_command("pi", seq, reason, bare.ago(minutes=70))

    def told(since):
        return [who for who, said in core.unanswered_changes("pi", bare.now, bare.ago(minutes=since))]
    assert told(60) == ["second"] * (1 + copy)
    assert told(0) == []  # a report made after it ran out
    core.db.execute("UPDATE node_commands SET published_at=NULL WHERE seq=?", (seq,))
    core.db.commit()
    assert told(60) == ["second"] * copy  # never sent: not carried out


@pytest.mark.parametrize("behind", [1, 24, 26, 28, 72])
def test_a_change_is_waited_for_however_old_the_last_report_is(bare, tmp_path, behind):
    """The node's clock may be behind, or newer reports still in its store: core cannot tell."""
    core = bare.core
    core.queue_command("pi", {"lines": {"a-cam": [SIDE]}}, bare.ago(minutes=70), "second")
    running(bare, tmp_path, 70, 65)
    since = bare.ago(minutes=30) - timedelta(hours=behind)
    assert core.unanswered_changes("pi", bare.now, since)


def test_a_change_made_while_the_node_empties_its_store_is_not_undone(bare, tmp_path):
    """Every clock is right. The link was down for 60 hours; of what the node kept only the oldest part came before it
    broke again. In between the node carried out a change: its report and its answer wait behind the rest."""
    for hours in range(66, 60, -1):
        both(bare, hours * 60)
    for hours in range(60, 50, -1):
        both(bare, hours * 60, arrived=65)
    seq = bare.core.queue_command("pi", {"lines": {"a-cam": [GATE, SIDE]}}, bare.ago(minutes=64), "second")
    running(bare, tmp_path, 64, 0)
    assert bare.core.commands()[0]["state"] == "expired"
    admin = bare.client("admin")
    there = drawn(admin)
    assert there["unknown"] == {"lines": "waiting"} and [x["name"] for x in there["lines"]] == ["Gate"]
    push(admin, drawn_from({"lines": {"a-cam": [GATE, {**SIDE, "name": "Mine"}]}},
                           {"lines": stamp_of("lines", [GATE])}), 409)
    answered(bare, seq, "rejected")  # as a node does whose clock really is far behind
    assert drawn(admin)["unknown"] == {}


def test_what_a_later_change_did_to_a_camera_settles_the_older_ones(bare, tmp_path):
    core = bare.core
    core.queue_command("pi", {"lines": {"a-cam": [SIDE]}, "zones": {"a-cam": [YARD]}}, bare.ago(minutes=80), "second")
    running(bare, tmp_path, 80, 10)
    later = core.queue_command("pi", {"lines": {"a-cam": [GATE]}}, bare.ago(minutes=9), "admin")
    running(bare, tmp_path, 9, 1)
    answered(bare, later)
    assert core.unanswered_changes("pi", bare.now, bare.ago(minutes=90)) == [("second", {"zones": {"a-cam": [YARD]}})]


def test_a_line_that_is_reported_now_is_never_gone(site):
    """Also before the list of the cameras has it, and beside a camera that the list leaves out."""
    cameras.update(site.core, site.now)
    client = site.client("operator")
    report(site, 1, "Drive", lines=("Gate", "New"))
    site.ok(0)
    report(site, 1, "Lab", lines=("Bench",), sensor="sim-cam", simulated=True)
    for name in ("Gate", "New", "Bench"):
        site.store("vision.person.crossed_in", 0, zone=name, simulated=name == "Bench",
                   sensor="sim-cam" if name == "Bench" else "a-cam")
    assert {x["line"] for x in client.get("/api/lines").json()} == {"Gate", "New", "Bench"}
    lines = client.get("/api/summary?days=1&source=all").json()["lines"]
    assert {name: line.get("gone") for name, line in lines.items()} == {"Gate": None, "New": None, "Bench": None}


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


def test_a_node_that_was_on_a_version_from_before_the_lines(site):
    """A terminal can go back to one (the dashboard cannot, ADR-0037): it says nothing of lines, and drops them."""
    admin = site.client("admin")
    seq = push(admin, {"lines": {"a-cam": [TURNED]}}, 200)["seq"]
    ran_out = sort_key(format_ts(site.ago(minutes=18)))
    site.core.db.execute("UPDATE node_commands SET state='applied', expires=? WHERE seq=?", (ran_out, seq))
    site.core.db.commit()
    report(site, 16, "Drive", lines=("Gate",))
    opened = drawn(admin)
    report(site, 12, "Drive")  # the older one
    site.ok(11)
    now = drawn(admin)
    assert now["unknown"] == {"lines": "unsaid"} and now["lines"] == [] and now["stamps"].keys() == {"zones"}
    assert {c["sensor_id"]: c["can"] for c in admin.get("/api/lines/cameras").json()}["a-cam"] == "older"
    assert admin.get("/api/lines").json() == []
    stale = {"lines": {"a-cam": opened["stamps"]["lines"]}}
    assert "does not say" in push(admin, {"lines": {"a-cam": [SIDE]}, "started_from": stale}, 409)["detail"]
    report(site, 8, "Drive", count=0)  # and one that knows them again, without what was sent
    site.ok(7)
    now = drawn(admin)
    assert now["lines"] == [] and now["unknown"] == {} and now["sent"] == []
    push(admin, {"lines": {"a-cam": [SIDE]}, "started_from": stale}, 409)
    seq = push(admin, {"lines": {"a-cam": [SIDE]}, "started_from": {"lines": {"a-cam": now["stamps"]["lines"]}}},
               200)["seq"]
    prev, = site.core.db.execute("SELECT previous FROM node_command_meta WHERE seq=?", (seq,)).fetchone()
    assert json.loads(prev) == {"lines": {"a-cam": []}}  # and not what was sent before that


@pytest.mark.parametrize("ran_out, before", [(17, []), (16, [TURNED]), (15, [TURNED])])
def test_what_was_sent_stands_over_the_report_until_the_report_is_surely_newer(site, ran_out, before):
    """The camera reported none 16 minutes ago. A change that was still good then may have been carried out since."""
    admin = site.client("admin")
    report(site, 16, "Drive", count=0)
    site.ok(14)
    seq = push(admin, {"lines": {"a-cam": [TURNED]}}, 200)["seq"]
    site.core.db.execute("UPDATE node_commands SET state='applied', expires=? WHERE seq=?",
                         (sort_key(format_ts(site.ago(minutes=ran_out))), seq))
    site.core.db.commit()
    seq = push(admin, {"lines": {"a-cam": [SIDE]}}, 200)["seq"]
    prev, = site.core.db.execute("SELECT previous FROM node_command_meta WHERE seq=?", (seq,)).fetchone()
    assert json.loads(prev) == {"lines": {"a-cam": before}}


@pytest.mark.parametrize("arrived", ["the camera", "the camera and its zones"])
@pytest.mark.parametrize("sent", [True, False])
def test_a_report_that_is_still_arriving_does_not_say_that_the_lines_are_gone(site, arrived, sent):
    """Else Revert would take them away. A client that sends no stamps gets a change that cannot be reverted."""
    admin = site.client("admin")
    if sent:
        seq = push(admin, {"lines": {"a-cam": [TURNED]}}, 200)["seq"]
        site.core.db.execute("UPDATE node_commands SET state='applied', expires=? WHERE seq=?",
                             (sort_key(format_ts(site.ago(minutes=18))), seq))
        site.core.db.commit()
    report(site, 16, "Drive", lines=("Gate",))
    site.ok(14)
    report(site, 1, *["Drive"] * ("zones" in arrived))
    seq = push(admin, {"lines": {"a-cam": [SIDE]}}, 200)["seq"]
    prev = site.core.db.execute("SELECT previous FROM node_command_meta WHERE seq=?", (seq,)).fetchone()
    assert prev is None or prev[0] is None


def test_the_report_of_another_camera_that_is_still_arriving_is_no_hindrance(site):
    admin = site.client("admin")
    for minutes in (200, 140, 80, 20):
        report(site, minutes, "Road", lines=("Gate", "Path"), sensor="b-cam")
    site.ok(14)
    report(site, 1, "Road", lines=("Gate",), count=2, sensor="b-cam")  # Path is on its way
    assert {x["sensor_id"] for x in admin.get("/api/lines").json()} == {"a-cam", "b-cam"}
    seq = push(admin, {"lines": {"a-cam": [SIDE]}}, 200)["seq"]
    prev, = site.core.db.execute("SELECT previous FROM node_command_meta WHERE seq=?", (seq,)).fetchone()
    assert json.loads(prev) == {"lines": {"a-cam": [{"name": "Gate", "points": [POINTS[:2], POINTS[2:]]}]}}


@pytest.mark.parametrize("before", [0, 1])
def test_a_report_of_zones_that_broke_off_is_not_taken_for_all_of_them(tmp_path, monkeypatch, before):
    """The camera's first report, or one with a zone more than the one before: without the number of zones core took
    what had come for all of them, and a change sent then could be reverted only to that part."""
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    stop_clock(monkeypatch, now)
    s = Site(tmp_path, now)
    if before:
        s.report(20, "Drive")
        s.store("sensor.lines", 20, zones=1)
    s.report(1)
    s.store("sensor.lines", 1, zones=2)
    s.store("sensor.zones", 1, zone="Drive", polygon=SQUARE)
    s.ok(0)
    rules = AlertRules(s.core)
    assert rules.heard_lately(s.now)["pi", "a-cam"][1] is False
    said, certain = rules.zones_described(s.now)["pi", "a-cam"]
    assert [e["zone"] for e in said] == ["Drive"] and certain is False
    assert rules.lines_offered(s.now) == set()  # a number of zones is no word about lines
    change = {"zones": {"a-cam": [{"name": "Door", "polygon": [[0, 0], [1, 0], [1, 1]]}]}}
    s.status(0)
    assert "not certain which zones" in push(s.client("admin"), change, 409)["detail"]
    s.store("sensor.zones", 1, zone="Yard", polygon=SQUARE)  # the rest arrives
    assert rules.heard_lately(s.now)["pi", "a-cam"][1] is True
    assert rules.zones_described(s.now)["pi", "a-cam"][1] is True
    sent = push(s.client("admin"), change, 200)
    [command] = [c for c in s.client("admin").get("/api/commands").json() if c["seq"] == sent["seq"]]
    assert command["no_previous"] is False, command
    s.core.close()


def test_a_report_that_broke_off_before_the_number_of_zones_is_not_taken_for_all_of_them(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    stop_clock(monkeypatch, now)
    s = Site(tmp_path, now)
    s.report(20, "Drive")
    s.store("sensor.lines", 20, count=0)
    s.store("sensor.lines", 20, zones=1)
    s.report(1)
    s.store("sensor.lines", 1, count=0)
    s.ok(0)
    s.status(0)
    rules = AlertRules(s.core)
    assert rules.heard_lately(s.now)["pi", "a-cam"][1] is False
    said, certain = rules.zones_described(s.now)["pi", "a-cam"]
    assert [e["zone"] for e in said] == ["Drive"] and certain is False
    change = {"zones": {"a-cam": [{"name": "Door", "polygon": [[0, 0], [1, 0], [1, 1]]}]}}
    assert "not certain which zones" in push(s.client("admin"), change, 409)["detail"]
    s.core.close()


def test_a_node_that_went_back_to_older_software_is_taken_at_its_word_after_a_while(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    stop_clock(monkeypatch, now)
    s = Site(tmp_path, now)
    s.report(200, "Drive")
    s.store("sensor.lines", 200, zones=1)
    for minutes in (140, 80, 20):
        s.report(minutes, "Drive")
    s.ok(0)
    assert AlertRules(s.core).heard_lately(s.now)["pi", "a-cam"][1] is True
    s.core.close()


def test_a_zone_and_a_line_of_one_name_are_both_there(tmp_path, monkeypatch):
    """The simulated camera and a plugin need not keep the names apart."""
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    stop_clock(monkeypatch, now)
    s = Site(tmp_path, now)
    s.report(1)
    s.store("sensor.lines", 1, count=1)
    s.store("sensor.lines", 1, zones=1)
    s.store("sensor.zones", 1, zone="Drive", polygon=SQUARE)
    s.store("sensor.lines", 1, zone="Drive", points=POINTS)
    s.ok(0)
    rules = AlertRules(s.core)
    assert rules.heard_lately(s.now)["pi", "a-cam"][1] is True
    said, certain = rules.zones_described(s.now)["pi", "a-cam"]
    assert sorted(e["event_type"] for e in said) == ["sensor.lines", "sensor.zones"] and certain is True
    s.core.close()
