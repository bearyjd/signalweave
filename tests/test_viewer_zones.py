"""What the API gives a viewer of a camera's activity in a zone that it masks now, and of the times of status reports:
nothing, on any route, and no figure from which it follows. An operator gets what was there."""
import json
import random
from datetime import datetime, timedelta, timezone
from difflib import unified_diff

import pytest
from signalweave_core import CoreService
from signalweave_core.alertrules import AlertRules
from signalweave_core.attention import Attention
from signalweave_core.history import Selection, batches
from signalweave_core.privacy_surface import recorded_filters
from signalweave_core.walktest import WalkTests
from signalweave_events import format_ts, make_event

pytest.importorskip("fastapi")
import signalweave_api.app as api_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from signalweave_api.app import create_app  # noqa: E402
from signalweave_api.auth import AuthStore  # noqa: E402

UTC = timezone.utc
PW = "correct horse battery"
H = {"x-signalweave": "1"}
SQUARE = [0.1, 0.1, 0.9, 0.1, 0.9, 0.9]
SYSTEM = {"kind": "system", "level": "all", "cooldown": 30, "enabled": True}


class Site:
    def __init__(self, tmp_path, now=None):
        self.now = now or datetime.now(UTC)
        self.db, self.auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
        accounts = AuthStore(self.auth)
        for role in ("viewer", "operator", "admin"):
            accounts.set_user(role, PW, role)
        self.core = CoreService(self.db)
        self.app = create_app(self.db, self.auth, secure_cookie=False, tz_name="UTC")

    def ago(self, **kw):
        return self.now - timedelta(**kw)

    def store(self, kind, minutes, *, arrived=None, node="pi", sensor="a-cam", zone=None, simulated=False, **metadata):
        """`minutes` ago by the edge's clock; `arrived`: by core's."""
        e = make_event(event_type=kind, when=self.ago(minutes=minutes), sensor_id=sensor, node_id=node, adapter="test",
                       zone=zone, synthetic=simulated, retention_category="standard", metadata=metadata)
        got = self.core.ingest(json.dumps(e.to_dict()), self.ago(minutes=minutes if arrived is None else arrived))
        assert got == "accepted"
        return e.event_id

    def report(self, minutes, *zones, polygon=SQUARE, **kw):
        self.store("sensor.adapter", minutes, adapter="yolo", synthetic=False, vision_events=True, vehicle_events=True,
                   **kw)
        for zone in zones:
            self.store("sensor.zones", minutes, zone=zone, polygon=polygon, **kw)

    def visit(self, minutes, zone, track, **kw):
        return [self.store("vision.vehicle.entered", minutes, zone=zone, track_id=track, **kw),
                self.store("vision.vehicle.exited", minutes - 1, zone=zone, track_id=track, dwell_s=60, **kw)]

    def ok(self, minutes, **kw):
        self.store("sensor.health", minutes, state="ok", **kw)

    def status(self, minutes, node="pi"):
        self.store("node.status", minutes, node=node, sensor=f"{node}-supervisor", remote_settings=False,
                   commands_refused=0)

    def client(self, role):
        c = TestClient(self.app, base_url="http://localhost")
        assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
        return c

    def range(self, **kw):
        return {"since": format_ts(self.ago(days=2)), "until": format_ts(self.now + timedelta(hours=1)), **kw}


@pytest.fixture
def site(tmp_path):
    s = Site(tmp_path)
    yield s
    s.core.close()


@pytest.fixture
def masked(site):
    """a-cam saw things in Porch and Drive and masks Porch now; b-cam watches a Porch of its own."""
    site.report(300, "Porch", "Drive")
    site.report(300, "Porch", sensor="b-cam")
    site.hidden = site.visit(290, "Porch", "t1") + site.visit(280, "Porch", "t2")
    site.hidden.append(site.store("vision.vehicle.entered", 270, zone="Porch", track_id="t3"))  # still there
    site.shown = site.visit(260, "Drive", "t4") + site.visit(250, "Porch", "t5", sensor="b-cam")
    site.shown.append(site.store("vision.motion.detected", 240))  # names no zone
    site.report(200, "Drive")
    for minutes in (199, 60, 1):
        for sensor in ("a-cam", "b-cam"):
            site.ok(minutes, sensor=sensor)
            site.report(minutes, *(["Drive"] if sensor == "a-cam" else ["Porch"]), sensor=sensor)
    return site


def vision(events):
    return {e["event_id"] for e in events if e["event_type"].startswith("vision.")}


# -- the routes ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("query", ["limit=1000", "prefix=vision.", "type=vision.vehicle.entered"])
def test_events(masked, query):
    viewer, operator = (masked.client(r).get(f"/api/events?{query}").json() for r in ("viewer", "operator"))
    assert vision(viewer) <= set(masked.shown) and vision(viewer) == vision(operator) - set(masked.hidden)
    assert vision(operator) & set(masked.hidden)


def test_hidden_events_do_not_use_up_the_limit(masked):
    masked.visit(50, "Porch", "t9")
    got = masked.client("viewer").get("/api/events?prefix=vision.&limit=5").json()
    assert vision(got) == set(masked.shown)


def test_history_counts_and_pages_without_them(masked):
    viewer, seen, cursor, total = masked.client("viewer"), [], None, None
    while True:
        r = viewer.get("/api/history", params=masked.range(limit=2, **({"cursor": cursor} if cursor else {}))).json()
        seen += [e["event_id"] for e in r["events"]]
        total, cursor = r["total"] if total is None else total, r["next"]  # only the first page has it
        assert r["limited"] is True
        if not r["more"]:
            break
    assert len(seen) == len(set(seen)) == total == len(masked.shown) + 6, "with the health reports"
    assert not set(seen) & set(masked.hidden)
    r = masked.client("operator").get("/api/history", params=masked.range(limit=1000)).json()
    assert set(masked.hidden) <= vision(r["events"]) and "limited" not in r


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_a_hidden_zone_is_answered_as_an_unknown_one(masked, order, monkeypatch):
    viewer = masked.client("viewer")
    stop_clock(monkeypatch, masked.now)  # the answers say up to when they are

    def ask(**kw):
        r = viewer.get("/api/history", params=masked.range(order=order, **kw))
        return r.status_code, {k: v for k, v in r.json().items() if k != "next"}
    assert ask(zone="Porch", sensor="a-cam") == ask(zone="Nowhere", sensor="a-cam")
    assert ask(zone="Porch")[1]["total"] == 2, "of b-cam"
    masked.report(0, sensor="b-cam")
    assert ask(zone="Porch") == ask(zone="Nowhere")


def test_choices(masked):
    viewer, operator = masked.client("viewer"), masked.client("operator")

    def ask(who):
        r = who.get("/api/history/choices", params=masked.range()).json()
        return r["zones"], {t["name"]: t["count"] for t in r["types"]}["vision.vehicle.entered"], "limited" in r
    assert ask(viewer) == (["Drive", "Porch"], 2, True) and ask(operator) == (["Drive", "Porch"], 5, False)
    masked.report(0, sensor="b-cam")
    assert ask(viewer) == (["Drive"], 1, True) and ask(operator) == (["Drive", "Porch"], 5, False)


def test_a_list_that_a_mask_changes_has_to_be_loaded_again(masked):
    viewer = masked.client("viewer")
    first = viewer.get("/api/history", params=masked.range(limit=2)).json()
    more = masked.range(limit=2, cursor=first["next"])
    assert viewer.get("/api/history", params=more).status_code == 200
    masked.report(0, sensor="b-cam")
    assert viewer.get("/api/history", params=more).status_code == 422


def stop_clock(monkeypatch, now):
    """The API answers as of `now`. Two installs that are compared are asked seconds apart: without this a quarter or a
    full hour that ends in between changes the timeline and the digest."""
    class Stopped(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)
    monkeypatch.setattr(api_app, "datetime", Stopped)


def test_no_figure_for_a_viewer_depends_on_what_a_masked_zone_held(tmp_path, monkeypatch):
    """Two installs that differ only in that."""
    now = datetime.now(UTC)
    stop_clock(monkeypatch, now + timedelta(seconds=1))  # a visit of exactly 7 days ago is out of the 7 days
    urls = ["/api/summary?days=7", "/api/summary?days=7&source=real", "/api/digest", "/api/digest?hours=72",
            "/api/progress", "/api/first-run", "/api/attention", "/api/alerts", "/api/alerts/history",
            "/api/sensors/timeline", "/api/sensors"]

    def answers(name, role, hidden):
        (tmp_path / name).mkdir()
        s = Site(tmp_path / name, now)
        try:
            s.report(300, "Porch", "Drive")
            for day in range(2, 40):
                for i in range(3 if hidden else 0):
                    s.visit(day * 1440 + 9 * i, "Porch", f"t{day}{i}")
                s.visit(day * 1440 + 100, "Drive", f"t9{day}")
            if hidden:
                s.store("vision.vehicle.entered", 270, zone="Porch", track_id="t3")
            s.report(200, "Drive")
            for m in range(195, -1, -5):
                s.ok(m)
            s.report(0, "Drive")
            AlertRules(s.core).save(SYSTEM, s.now, s.now, "op")
            c = s.client(role)
            return {u: c.get(u).json() for u in urls}
        finally:
            s.core.close()

    def same(a, b, url):  # without what is made anew each time, and the times that the two may be told differently
        drop = ("generated", "since", "start", "first", "last", "first_seen", "last_seen", "rule", "rules", "id",
                "from", "until", "window")
        if url == "/api/sensors":
            return [set(x[url]) for x in (a, b)] == [{"a-cam"}] * 2
        return {k: v for k, v in a[url].items() if k not in drop} == {k: v for k, v in b[url].items() if k not in drop}
    with_, without = answers("a", "viewer", True), answers("b", "viewer", False)
    assert [u for u in urls if not same(with_, without, u)] == []
    assert with_["/api/summary?days=7"]["zones"] == {"Drive": 5} and with_["/api/summary?days=7"]["limited"] is True
    operator = answers("c", "operator", True)
    assert operator["/api/summary?days=7"]["zones"] == {"Drive": 5, "Porch": 16}
    assert operator["/api/summary?days=7"]["vehicles_present"] == 1 and "limited" not in operator["/api/digest"]


def test_last_seen_is_not_the_time_of_an_event_a_viewer_is_not_told_of(masked):
    """A mask set with the clock set back, and a device that came home."""
    masked.ok(20, sensor="lan")
    masked.store("presence.enrolled_device", 10, sensor="lan", enrollment_ref="tablet", present=True)
    masked.ok(20, sensor="old-cam")
    masked.report(20, "Yard", sensor="old-cam")
    masked.store("vision.vehicle.entered", 10, sensor="old-cam", zone="Yard", track_id="t7")
    masked.report(15, sensor="old-cam", arrived=5)

    def last(role):
        got = masked.client(role).get("/api/sensors").json()
        return [got[s]["last_seen"][:19] for s in ("lan", "old-cam")]
    assert last("viewer") == [format_ts(masked.ago(minutes=20))[:19]] * 2
    assert last("operator") == [format_ts(masked.ago(minutes=10))[:19]] * 2


def test_a_hidden_event_does_not_say_whether_an_alert_is_about_simulated_data(site):
    site.report(30, "Porch")
    site.report(20)
    for minutes in range(19, -1, -3):
        site.store("sensor.health", minutes, state="failed", simulated=True)
    site.store("vision.vehicle.entered", -5, arrived=25, zone="Porch", track_id="t1")
    AlertRules(site.core).save(SYSTEM, site.now, site.now, "op")
    for role, simulated in (("viewer", 1), ("operator", 0)):
        [alert] = site.client(role).get("/api/alerts").json()["alerts"]
        assert (alert["count"], alert["simulated"]) == (1, simulated), role


VIEWER_ROUTES = [
    "/api/events?limit=1000", "/api/events?prefix=vision.&limit=5", "/api/history?RANGE",
    "/api/history?RANGE&order=desc", "/api/history/choices?RANGE", "/api/summary?days=7",
    "/api/summary?days=7&source=real", "/api/summary?days=7&source=simulated", "/api/digest",
    "/api/digest?hours=72", "/api/progress", "/api/first-run",
    "/api/sensors", "/api/sensors/timeline", "/api/attention", "/api/attention/maintenance", "/api/alerts",
    "/api/alerts/history?days=7", "/api/rf", "/api/privacy"]


@pytest.mark.parametrize("seed", range(10))
def test_no_answer_to_a_viewer_changes_with_hidden_events(tmp_path, monkeypatch, seed):
    """Random data, stored with and without the events of a zone that is masked now and those for operators only. They
    come at any time, also after an outage ahead of the reports, or long before the first. In every second run the edge
    has only just come back, and nothing but such events has arrived yet."""
    now, just_back = datetime.now(UTC).replace(microsecond=0), seed % 2 == 1
    stop_clock(monkeypatch, now + timedelta(seconds=10))  # after the last report, which comes 6 s after `now`

    def answers(name, hidden):
        (tmp_path / name).mkdir()
        s, pick = Site(tmp_path / name, now), random.Random(seed)
        rows = []
        for sensor in ("a-cam", "b-cam"):
            rows += [(m + (0.3 if sensor == "a-cam" else 0.2), "report", sensor) for m in range(2 * 1440, 0, -60)]
            state = "ok"
            for m in range(2 * 1440, -1, -5):
                if pick.random() < 0.03:
                    state = pick.choice(["ok", "failed", "degraded"])
                rows.append((m + (0.5 if sensor == "a-cam" else 0.4), "health", (sensor, state, pick.random() < 0.5)))
        for n in range(150):
            m, ahead = pick.randrange(2, 2 * 1440) + n / 1000, pick.choice([0, 0, -50, 300])
            sensor, zone = pick.choice([("a-cam", "Porch"), ("a-cam", "Drive"), ("b-cam", "Porch"), ("a-cam", None)])
            rows.append((m, "seen", (sensor, zone, ahead, f"t{n}", pick.random() < 0.3)))
        rows += [(pick.randrange(1, 2 * 1440) + n / 100, "home", pick.random() < 0.5) for n in range(20)]
        rows += [(pick.randrange(3, 20) * 1440 + n, "seen", ("a-cam", "Porch", 0, f"o{n}", False)) for n in range(3)]
        outages = [(pick.randrange(1100, 2700), pick.randrange(200, 1000), pick.random() < 0.5)]
        if just_back:
            outages.append((pick.randrange(125, 180), 0, False))
        came = []
        for m, what, of in rows:
            arrived = m
            for begin, end, kept in outages:
                if end < m < begin:  # it was off, or it kept what it made: that comes in any order
                    secret = what == "home" or what == "seen" and of[:2] == ("a-cam", "Porch")
                    arrived = end + pick.random() * 0.1 if secret or kept else None
            if arrived is not None:
                came.append((arrived, m, what, of))
        for arrived, m, what, of in sorted(came, key=lambda r: -r[0]):
            if what == "report":
                masked = of == "a-cam" and m < 1000
                s.report(m, *(["Drive"] if masked else ["Porch", "Drive"]), sensor=of, arrived=arrived)
            elif what == "health":
                s.store("sensor.health", m, sensor=of[0], state=of[1], simulated=of[2], arrived=arrived)
            elif what == "home" and hidden:
                s.store("presence.enrolled_device", m, sensor="a-cam" if of else "ble", zone="Hall",
                        enrollment_ref="tablet", present=of, arrived=arrived)
            elif what == "seen" and (hidden or of[:2] != ("a-cam", "Porch")):
                s.store("vision.vehicle.entered", m + of[2], arrived=arrived, sensor=of[0], zone=of[1], track_id=of[3],
                        simulated=of[4])
        if not just_back:
            s.store("sensor.health", 0, sensor="a-cam", state="failed", simulated=True)
            s.store("sensor.health", -0.1, sensor="b-cam", state="ok")
        for rule in (SYSTEM, *({"kind": "activity", "type": "vision.vehicle.entered", "zone": zone,
                                "days": list(range(7)), "start": 0, "end": 0, "source": "all", "cooldown": 1440,
                                "enabled": True} for zone in (None, "Drive", "Hall"))):
            with monkeypatch.context() as m:  # an operator saved them when both were in use
                m.setattr(AlertRules, "names_in_use", lambda *a: ({"Drive", "Hall"}, set()))
                AlertRules(s.core).save(rule, now, now, "op")
        c, span = s.client("viewer"), f"since={format_ts(s.ago(days=3))}&until={format_ts(s.ago(hours=-2))}&limit=1000"
        try:
            return {u: c.get(u.replace("RANGE", span)).json() for u in VIEWER_ROUTES}
        finally:
            s.core.close()

    def plain(value):
        """Without what is made anew each time: ids, and the time of the answer."""
        if isinstance(value, dict):
            return {k: plain(v) for k, v in value.items()
                    if k not in ("event_id", "id", "rule", "keys", "generated", "next", "since", "start", "as_of")}
        return [plain(v) for v in value] if isinstance(value, list) else value
    with_, without = answers("a", True), answers("b", False)
    assert "Porch" in json.dumps(with_["/api/history?RANGE"]) and with_["/api/alerts"]["alerts"]
    assert "Drive" in with_["/api/history/choices?RANGE"]["zones"]
    for url in VIEWER_ROUTES:
        a, b = (json.dumps(plain(x[url]), sort_keys=True, indent=1).splitlines() for x in (with_, without))
        assert not list(unified_diff(a, b, lineterm="", n=2))[:12], url


def test_what_is_over_the_whole_store_stays_with_operators(masked):
    viewer = masked.client("viewer")
    for url in ("/api/storage", "/api/zones", "/api/lines", "/api/walktests", "/api/countchecks",
                "/api/zones/suggestions", "/api/preview", "/api/preview/detections", "/api/alerts/choices"):
        assert viewer.get(url).status_code == 403, url
    assert viewer.get("/api/export", params=masked.range()).status_code == 403


def test_a_camera_that_was_off_for_over_a_week_shows_a_viewer_no_zone(site):
    """Nothing tells it from one whose mask was never reported."""
    days = 8 * 1440
    site.report(days, "Porch", arrived=days)
    site.visit(days - 10, "Porch", "t1")
    site.ok(1, sensor="b-cam")
    params = site.range(since=format_ts(site.ago(days=9)))
    assert site.client("viewer").get("/api/history/choices", params=params).json()["zones"] == []
    assert site.client("operator").get("/api/history/choices", params=params).json()["zones"] == ["Porch"]


def test_the_reads_still_use_an_index_that_ends_in_the_time(masked):
    if masked.core.storage.name != "sqlite":
        pytest.skip("reads SQLite's query plan")
    zones = tuple(sorted(AlertRules(masked.core).zones_shown(masked.now)))
    assert ("pi", "a-cam", "Drive") in zones
    for allowed in (zones, ()):
        for kw in ({}, {"event_type": "vision.vehicle.entered"}, {"node": "pi", "sensor": "a-cam"}, {"zone": "Drive"}):
            q, args = Selection(format_ts(masked.ago(days=1)), format_ts(masked.now), zones=allowed, **kw).where()
            plan = " | ".join(r[3] for r in masked.core.db.execute(
                f"EXPLAIN QUERY PLAN SELECT ts, rowid, body FROM events WHERE {q} ORDER BY ts, rowid LIMIT 9", args))
            index = {"event_type": "ix_events_type_ts", "node": "ix_events_sensor_ts"}.get(next(iter(kw), ""),
                                                                                         "ix_events_ts")
            assert f"SEARCH events USING INDEX {index}" in plan and "TEMP B-TREE FOR ORDER" not in plan, plan


def test_reading_all_batches_gives_the_allowed_events_once(masked):
    zones = tuple(sorted(AlertRules(masked.core).zones_shown(masked.now)))
    sel = Selection(format_ts(masked.ago(days=1)), format_ts(masked.now), zones=zones)
    got = [e["event_id"] for b in batches(masked.core, sel, 3) for e in b]
    assert len(got) == len(set(got)) and set(masked.shown) <= set(got) and not set(masked.hidden) & set(got)


def test_an_export_counts_and_finds_its_end_in_one_state(masked):
    """Else a deletion between the two could make it look empty."""
    if masked.core.storage.name != "sqlite":
        pytest.skip("reads SQLite's statements")
    said = []
    masked.core.db.set_trace_callback(said.append)
    next(batches(masked.core, Selection(format_ts(masked.ago(days=1)), format_ts(masked.now))))
    masked.core.db.set_trace_callback(None)
    assert said[0] == "BEGIN" and "COUNT(*)" in said[1] and "received_at" in said[2] and said[3] == "COMMIT"


@pytest.mark.parametrize("prefix,kept", [("node.status", True), ("node.", True), ("sensor.health", False), ("", False)])
def test_only_a_deletion_that_may_reach_health_reports_takes_an_outage_from_a_viewers_history(site, prefix, kept):
    for m in [*range(300, 200, -5), *range(100, -1, -5)]:
        site.ok(m)
        site.ok(m, node="po", sensor="po-cam")
    for m in range(200, 100, -5):
        site.ok(m, node="po", sensor="po-cam")
    site.status(150)
    AlertRules(site.core).save(SYSTEM, site.now, site.now, "op")

    def outages():
        return [e for e in site.client("viewer").get("/api/alerts/history").json()["entries"]
                if e["node"] == "pi" and e["last"]]
    before = outages()
    assert len(before) == 1
    site.core.delete_events(site.now, "admin", since=format_ts(site.ago(minutes=151)),
                            until=format_ts(site.ago(minutes=149, seconds=30)), prefix=prefix)
    assert [(e["first"], e["last"]) for e in outages()] == [(e["first"], e["last"]) for e in before if kept]


# -- times of status reports ---------------------------------------------------------------------------------------
def test_a_viewer_is_not_told_since_when_a_node_is_silent(site):
    site.status(40, node="ghost")
    for m in range(30, -1, -5):
        site.store("sensor.health", m, state="failed")
    AlertRules(site.core).save(SYSTEM, site.now, site.now, "op")
    Attention(site.core).evaluate(site.now)
    since = format_ts(site.ago(minutes=25))

    def seen(role):
        c = site.client(role)
        issues = {i["node"]: i for g in c.get("/api/attention").json()["nodes"] for i in g["issues"]}
        [alert], entries = c.get("/api/alerts").json()["alerts"], c.get("/api/alerts/history").json()["entries"]
        standing = {e["node"]: e["first"] for e in entries if e["last"] is None}
        return {n: i["first_seen"] for n, i in issues.items()}, alert["latest"], alert["count"], standing, entries
    failed = format_ts(site.ago(minutes=30))
    first, latest, count, standing, _ = seen("operator")
    assert first == standing == {"ghost": since, "pi": failed} and (latest, count) == (since, 2)
    first, latest, count, standing, entries = seen("viewer")
    assert first == standing == {"ghost": None, "pi": failed} and (latest, count) == (failed, 2)
    assert entries[0]["first"] is None and entries[0]["quiet"] is False


def test_a_banner_about_nodes_alone_has_no_time_for_a_viewer(site):
    site.status(40, node="ghost")
    site.ok(0)
    AlertRules(site.core).save(SYSTEM, site.now, site.now, "op")
    [alert] = site.client("viewer").get("/api/alerts").json()["alerts"]
    assert (alert["count"], alert["latest"], alert["nodes"]) == (1, None, [{"node": "ghost", "count": 1}])


# -- the operators' map and editor -----------------------------------------------------------------------------------
def mapped(site):
    return {(z["sensor_id"], z["zone"]): z["polygon"][0][0] for z in site.client("operator").get("/api/zones").json()}


OTHER = [0.2, *SQUARE[1:]]
GATE = {"zones": {"a-cam": [{"name": "Gate", "polygon": [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9]]}]}}


def uncertain(site):
    """What the editor is told, after a check that the server holds to it: a push, a walk test."""
    said = {z.get("uncertain", False) for z in site.client("operator").get("/api/zones").json()
            if z["sensor_id"] == "a-cam"}
    admin = site.client("admin")
    push = admin.post("/api/nodes/pi/settings", json=GATE, headers=H)
    if push.status_code == 200:
        site.core.fail_command("pi", push.json()["seq"], "test", site.now)
    else:
        assert push.status_code == 409 and "not certain" in push.json()["detail"], push.text
        assert "Wait for its next report" in push.json()["detail"]
    walk = admin.post("/api/walktests", json={"node": "pi", "sensor": "a-cam"}, headers=H).status_code
    if said:
        assert said == {push.status_code == 409} and walk == (409 if push.status_code == 409 else 200)
    return push.status_code == 409


def previous(site):
    """The zones that a push saves, to be put back by a revert."""
    r = site.client("admin").post("/api/nodes/pi/settings", json=GATE, headers=H)
    assert r.status_code == 200, r.text
    (value,) = site.core.db.execute("SELECT previous FROM node_command_meta WHERE seq=?",
                                    (r.json()["seq"],)).fetchone() or (None,)
    site.core.fail_command("pi", r.json()["seq"], "test", site.now)
    return value and [z["name"] for z in json.loads(value)["zones"]["a-cam"]]


@pytest.mark.parametrize("path,body", [("/api/nodes/pi/settings", GATE),
                                       ("/api/walktests", {"node": "pi", "sensor": "a-cam"})])
def test_what_is_checked_is_what_is_used(site, monkeypatch, path, body):
    """The report that settles it is stored as soon as the server has read the zones and lets others write."""
    site.report(60, "Porch", "Drive")
    site.report(20, "Drive", polygon=OTHER, arrived=1)
    read, came = AlertRules.zones_described, []

    def described(self, now):
        said = read(self, now)
        if not came and not self.db.in_transaction:
            mine, site.core = site.core, CoreService(site.db)  # this is the thread of the request
            came.append(site.report(0, "Drive", polygon=OTHER))
            site.core.close()
            site.core = mine
        return said
    monkeypatch.setattr(AlertRules, "zones_described", described)
    r = site.client("admin").post(path, headers=H, json=body)
    assert r.status_code == 409, "what was read first was not certain"
    assert site.core.db.execute("SELECT COUNT(*) FROM node_command_meta").fetchone() == (0,)
    assert WalkTests(site.core).walked(site.now + timedelta(days=1)) == set()


def test_a_late_older_report_stops_the_editing_until_the_next_report(site):
    site.report(60, "Porch", "Drive")
    assert not uncertain(site) and previous(site) == ["Drive", "Porch"]
    site.report(90, "Drive", arrived=50, polygon=OTHER)
    assert uncertain(site)
    assert mapped(site) == {("a-cam", "Drive"): 0.2, ("a-cam", "Porch"): 0.1}, "all that were named"
    site.report(40, "Porch", "Drive")
    assert not uncertain(site) and previous(site) == ["Drive", "Porch"]


def test_a_report_with_fewer_zones_is_not_put_back_before_it_is_all_here(site):
    """The others may be on their way, and Revert would take them away."""
    site.report(60, "Porch", "Drive")
    site.report(1, "Drive")
    assert previous(site) is None
    site.ok(0)  # a node delivers in order: Porch is gone
    assert previous(site) == ["Drive"]


def test_a_late_report_that_says_the_same_changes_nothing(site):
    site.report(60, "Porch", "Drive")
    site.report(90, "Porch", "Drive", arrived=50)
    assert not uncertain(site) and previous(site) == ["Drive", "Porch"]


@pytest.mark.parametrize("zones,polygon", [(("Porch",), OTHER), (("Porch", "Drive"), SQUARE), ((), SQUARE)])
def test_any_difference_counts(site, zones, polygon):
    """A shape, one more zone, none at all."""
    site.report(60, "Porch")
    site.report(90, *zones, arrived=50, polygon=polygon)
    assert uncertain(site) and ("a-cam", "Porch") in mapped(site)


def test_a_backlog_in_order_is_uncertain_only_while_it_is_older_than_the_map_shows(site):
    for minutes in (400, 340, 280):
        site.report(minutes, "Porch", arrived=10)
    assert uncertain(site) and mapped(site) == {("a-cam", "Porch"): 0.1}, "a newer one may be on its way"
    site.report(9, "Porch", "Drive")
    assert not uncertain(site) and previous(site) == ["Drive", "Porch"]


def test_a_clock_that_was_set_back_and_then_corrected(site):
    site.report(60, "Porch", "Drive")
    site.report(1500, "Drive", arrived=50)
    assert uncertain(site), "a day back"
    site.report(1440, "Drive", arrived=5)
    assert uncertain(site)
    site.report(4, "Drive")
    assert not uncertain(site) and mapped(site) == {("a-cam", "Drive"): 0.1}


def test_a_clock_that_stays_a_day_behind_is_never_taken_for_no_zones(site):
    for minutes in (70, 10):
        site.report(1440 + minutes, "Porch", arrived=minutes)
    assert uncertain(site) and mapped(site) == {("a-cam", "Porch"): 0.1}


def test_a_camera_is_known_while_it_reports_and_when_its_last_report_is_all_here(site):
    """An empty map can mean "none" or "not known": this tells the two apart."""
    def heard(sensor="a-cam", minutes=0):
        return AlertRules(site.core).heard_lately(site.ago(minutes=minutes)).get(("pi", sensor))
    assert heard() is None
    site.report(300, "Porch", "Drive")
    assert heard() is None and heard(minutes=290) == (site.ago(minutes=300), True)
    assert heard(minutes=180) == (site.ago(minutes=300), True)  # two hours are not yet too long
    assert heard(minutes=179) is None
    site.report(30, "Porch", "Drive", arrived=20)
    assert heard() == (site.ago(minutes=30), True)  # when it was made, not when it came
    site.report(10, "Drive")
    assert heard() == (site.ago(minutes=10), False)  # Porch was masked, or it is on its way
    site.ok(9, node="other")
    assert heard() == (site.ago(minutes=10), False)
    site.ok(8, sensor="b-cam")
    assert heard() == (site.ago(minutes=10), True)  # a node delivers in order
    site.report(5, "Drive", "Gate")
    assert heard() == (site.ago(minutes=5), True) and heard("b-cam") is None
    site.report(150, "Drive", "Gate", sensor="b-cam", arrived=3)
    assert heard("b-cam") == (site.ago(minutes=150), True)  # it came just now, so the camera is not silent
    site.report(200, "Drive", "Gate", sensor="c-cam", arrived=160)
    site.report(100, "Drive", "Gate", sensor="c-cam", arrived=150)
    assert heard("c-cam") == (site.ago(minutes=150), True)  # a clock that is ahead
    site.report(2, "Drive", "Gate", sensor="d-cam")
    site.report(1, "Drive", sensor="d-cam")
    assert heard("d-cam") == (site.ago(minutes=1), False)  # with only two reports as well


def test_a_camera_that_masks_every_zone_has_none_on_the_map(site):
    site.report(60, "Porch")
    site.report(40)
    assert mapped(site) == {} and not uncertain(site)


def test_a_camera_that_is_off_is_not_on_the_map_and_takes_a_push_as_before(site):
    site.report(200, "Porch")
    assert mapped(site) == {} and not uncertain(site) and previous(site) is None


def test_a_camera_that_is_uncertain_does_not_stop_the_others_or_the_switches(site):
    site.report(60, "Porch")
    site.report(60, "Porch", sensor="b-cam")
    site.report(90, arrived=50)
    assert uncertain(site)
    admin = site.client("admin")
    gate = GATE["zones"]["a-cam"]
    both = admin.post("/api/nodes/pi/settings", json={"zones": {"a-cam": gate, "b-cam": gate}}, headers=H)
    assert both.status_code == 409 and "a-cam" in both.json()["detail"] and "b-cam" not in both.json()["detail"]
    for body in ({"zones": {"b-cam": gate}}, {"adapters": {"a-cam": {"enabled": False}}}):
        assert admin.post("/api/nodes/pi/settings", json=body, headers=H).status_code == 200


@pytest.mark.parametrize("prefix,simulated,stops", [("", False, True), ("sensor.zones", False, True),
                                                     ("vision.vehicle.entered", False, False), ("", True, False)])
def test_a_deletion_of_the_newest_report_stops_the_editing(site, prefix, simulated, stops):
    site.report(100, "Porch")
    site.report(60, "Porch", "Drive")
    site.visit(59, "Porch", "t1")
    site.report(61, sensor="sim-cam")
    site.core.db.execute("UPDATE events SET synthetic=1 WHERE sensor_id='sim-cam'")
    site.core.db.commit()
    site.core.delete_events(site.ago(minutes=30), "admin", since=format_ts(site.ago(minutes=70)),
                            until=format_ts(site.ago(minutes=50)), prefix=prefix, simulated_only=simulated)
    assert uncertain(site) is stops
    site.report(20, "Porch", "Drive")
    assert not uncertain(site)


# -- a deletion that takes the newest report ------------------------------------------------------------------------
@pytest.mark.parametrize("prefix", ["", "sensor.", "sensor.adapter"])
def test_deleting_the_report_of_a_mask_does_not_bring_the_zone_back(site, prefix):
    site.report(120, "Porch")
    site.visit(110, "Porch", "t1")
    site.report(60)

    def zones(viewer=True):
        return site.client("viewer" if viewer else "operator").get(
            "/api/history/choices", params=site.range()).json()["zones"]
    assert zones() == []
    site.core.delete_events(site.ago(minutes=30), "admin", since=format_ts(site.ago(minutes=70)),
                            until=format_ts(site.ago(minutes=50)), prefix=prefix)
    assert zones() == [] and zones(False) == ["Porch"]
    for minutes, shown in ((20, []), (-40, []), (-100, ["Porch"])):  # two hours of reports settle it
        site.report(max(minutes, -50), "Porch", arrived=minutes)
        assert zones() == shown, minutes


@pytest.mark.parametrize("since,until,prefix", [
    (70, 50, "vision.vehicle.entered"), (340, 310, ""), (70, 65, "")])
def test_a_deletion_that_took_no_newer_report_hides_nothing(site, since, until, prefix):
    """Of another type, of an earlier time (the reports after it go on for two hours), of nothing at all."""
    for minutes in (330, 300, 240, 180) if until == 310 else (120,):
        site.report(minutes, "Porch")
    site.visit(61, "Porch", "t1")
    site.core.delete_events(site.ago(minutes=30), "admin", since=format_ts(site.ago(minutes=since)),
                            until=format_ts(site.ago(minutes=until)), prefix=prefix)
    assert AlertRules(site.core).zones_shown(site.now) == {("pi", "a-cam", "Porch")}


@pytest.mark.parametrize("stamped,shown", [(50, True), (51, False)])
def test_a_report_from_the_end_of_the_deleted_range_on_is_the_newest(site, stamped, shown):
    site.report(80, "Porch")
    site.report(stamped, "Porch")
    site.core.delete_events(site.ago(minutes=30), "admin", since=format_ts(site.ago(minutes=70)),
                            until=format_ts(site.ago(minutes=50)), prefix="")
    assert (AlertRules(site.core).zones_shown(site.now) != set()) is shown


@pytest.mark.parametrize("deleted", [False, True])
def test_a_store_of_an_older_version_does_not_know_which_reports_are_gone(site, deleted):
    """Then no camera is a new one, and after any deletion only what comes from now on counts."""
    site.report(300, "Porch")
    with site.core.db:
        if deleted:
            site.core._audit_row(site.ago(minutes=290), "data.deleted", {"by": "admin", "prefix": True, "removed": 3})
        site.core.db.execute("DELETE FROM settings WHERE key='zone_reports_gone'")
    for backfill in (False, True):  # the API may come first: it does not know either
        again = CoreService(site.db, backfill=backfill)
        assert AlertRules(again).zones_shown(site.ago(minutes=299)) == set()
        again.close()
    for minutes in (240, 180, 120, 60, 1):
        site.report(minutes, "Porch")
        shown = minutes <= (120 if deleted else 180)
        assert (AlertRules(site.core).zones_shown(site.ago(minutes=minutes)) != set()) is shown, minutes
    site.report(1, "Porch", sensor="new-cam")
    assert (("pi", "new-cam", "Porch") in AlertRules(site.core).zones_shown(site.now)) is not deleted
    assert not uncertain(site)


def test_the_last_report_before_an_older_store_is_taken_over_does_not_count_either(site):
    site.store("sensor.zones", 120, zone="Porch", polygon=SQUARE)  # the last event there is
    with site.core.db:
        site.core._audit_row(site.ago(minutes=110), "data.deleted", {"by": "admin", "prefix": True, "removed": 3})
        site.core.db.execute("DELETE FROM settings WHERE key='zone_reports_gone'")
    CoreService(site.db).close()
    for minutes, shown in ((60, False), (0, False), (-60, True)):
        site.report(max(minutes, -50), "Porch", arrived=minutes)
        assert (AlertRules(site.core).zones_shown(site.ago(minutes=minutes)) != set()) is shown, minutes


def test_a_deletion_by_a_prefix_that_no_zone_report_has_hides_nothing(site):
    site.report(60, "Porch")
    kept, _ = site.visit(50, "Porch", "t1"), site.visit(40, "Porch", "t2")
    site.core.delete_events(site.ago(minutes=30), "admin", since=format_ts(site.ago(minutes=45)),
                            until=format_ts(site.ago(minutes=35)), prefix="vision.vehicle")
    got = site.client("viewer").get("/api/events?prefix=vision.").json()
    assert vision(got) == set(kept)


def test_deleting_everything_starts_afresh(site):
    site.report(60, "Porch")
    site.core.delete_events(site.ago(minutes=30), "admin", since=format_ts(site.ago(days=9)), until=format_ts(site.now))
    site.report(20, "Porch")
    assert not uncertain(site)
    assert AlertRules(site.core).zones_shown(site.now) == set(), "it may be a late one from before a mask"


def test_a_report_from_a_clock_that_is_ahead_does_not_outrun_a_deletion(site):
    site.report(60, "Porch", arrived=62)
    site.report(58, arrived=61)
    site.core.delete_events(site.ago(minutes=60, seconds=30), "admin", since=format_ts(site.ago(minutes=59)),
                            until=format_ts(site.now))
    assert AlertRules(site.core).zones_shown(site.now) == set()


def test_a_record_of_filters_keeps_the_first_64_characters_of_a_long_name(site):
    node, sensor = "n" * 100, "s" * 100
    site.ok(1, node=node, sensor=sensor)
    assert recorded_filters(site.core, node=node, sensor=sensor) == {"node": "n" * 64, "sensor": "s" * 64}
