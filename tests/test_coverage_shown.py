"""What was watched, beside every other answer (ADR-0029): the history, the export, the alerts, the messages that are
sent, the walk test, the radio page, the rain comparison, Home Assistant and the metrics. Everything here is made up."""
import csv
import importlib
import io
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("fastapi")
from coverage_site import SQUARE, WIDER, Site, at, stamp, told
from fastapi.testclient import TestClient
from signalweave_analytics import weather_effect_by_day
from signalweave_api import app as app_module
from signalweave_api import exporting
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService, cameras, delivery, homeassistant
from signalweave_core import alertrules as rules_module
from signalweave_core import coverage as coverage_module
from signalweave_core.alertrules import AlertRules
from signalweave_core.attention import Attention
from signalweave_core.coverage import ADAPTERS, EVERYTHING, Scope, coverage
from signalweave_core.walktest import NOT_SEEN, NOT_WATCHED, REDRAWN, SEEN, WalkTests
from signalweave_events import parse_ts

UTC = timezone.utc
PW = "correct horse battery"
HEADER = {"x-signalweave": "1"}
DAY = 24
CAR = "vision.vehicle.entered"
RULE = {"kind": "activity", "type": CAR, "zone": None, "days": [0, 1, 2, 3, 4, 5, 6], "start": 0, "end": 0,
        "source": "all", "cooldown": 30, "enabled": True}
SYSTEM = {"kind": "system", "level": "all", "cooldown": 5, "enabled": True}
BAND = {"band": "ism433", "power_dbm": -50.0, "noise_floor_dbm": -90.0, "occupancy": 0.1}
SPECTRUM = {"band": "ism433", "bins_dbm": [-90.0, -80.0]}
RAIN = {"temp_c": 4.0, "raining": True}


@pytest.fixture
def site():
    s = Site()
    yield s
    s.core.close()


@pytest.fixture
def served(tmp_path, monkeypatch):
    """The same with the routes; `served.at(hours)` sets their clock."""
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    s = Site(core=CoreService(db, node_rate=0))
    s.core.throwaway_data()
    s.clock = at(0)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return s.clock
    monkeypatch.setattr(app_module, "datetime", Clock)
    users, app, clients = AuthStore(auth), create_app(db, auth, secure_cookie=False, metrics_token="tok"), {}

    def get(route, role="admin", **params):
        if role not in clients:
            users.set_user(role, PW, role)
            clients[role] = TestClient(app, base_url="http://localhost")
            clients[role].post("/api/login", json={"username": role, "password": PW},
                               headers=HEADER).raise_for_status()
        answer = clients[role].get(route, params=params, headers={"authorization": "Bearer tok"})
        return answer.raise_for_status()

    def set_clock(hours):
        s.clock = at(hours)
    s.get, s.at = get, set_clock
    yield s
    s.core.close()


def history(site, since, until, role="admin", **filters):
    return site.get("/api/history", role, since=stamp(since), until=stamp(until), **filters).json()


def gaps(told):
    return {(s["node_id"], s["sensor_id"], g["reason"]) for g in told["gaps"] for s in g["sensors"]}


# -- the history: the filters choose the sensors ----------------------------------------------------------------------
@pytest.fixture
def mixed(served):
    """A camera, a weather station that fell silent, a radio that was switched off, and a door contact."""
    s = served
    s.running(48, "Porch")
    s.beats(0, 20, sensor="wx")
    s.put("weather.observation", 1, RAIN, sensor="wx")
    s.beats(0, 30, sensor="radio")
    s.put("rf.band_power", 1, BAND, sensor="radio")
    s.health(30 + 1 / 12, "disabled", sensor="radio")
    s.beats(0, 40, sensor="door", node="n2")
    s.health(40.05, "failed", sensor="door", node="n2")
    s.put("contact.state", 1, {"name": "front", "open": True}, sensor="door", node="n2", zone="Hall")
    s.put("node.status", 47, {"remote_settings": False, "commands_refused": 0}, sensor="n1-supervisor")
    s.at(48)
    return s


WX, RADIO, DOOR = ("n1", "wx", "not_heard"), ("n1", "radio", "off"), ("n2", "door", "failed")


@pytest.mark.parametrize("filters, gone, sensors", [
    ({}, {WX, RADIO, DOOR}, 4), ({"type": CAR}, set(), 1), ({"type": "weather.observation"}, {WX}, 1),
    ({"type": "rf.spectrum"}, {RADIO}, 1), ({"type": "contact.state"}, {DOOR}, 1),
    ({"type": "sensor.health"}, {WX, RADIO, DOOR}, 4), ({"node": "n1"}, {WX, RADIO}, 3), ({"node": "n2"}, {DOOR}, 1),
    ({"sensor": "porch"}, set(), 1), ({"sensor": "wx"}, {WX}, 1), ({"zone": "Porch"}, set(), 1),
    ({"zone": "Hall"}, {DOOR}, 1), ({"type": "gps.fix"}, set(), 0), ({"sensor": "typo"}, set(), 0)])
def test_the_filters_choose_what_had_to_be_watched(mixed, filters, gone, sensors):
    c = history(mixed, 0, 47, **filters)["coverage"]
    assert gaps(c) == gone and len(c["sensors"]) == sensors
    assert c["state"] == ("unknown" if not sensors else "partly" if gone else "watched")


def test_the_coverage_is_on_the_first_page_only(mixed):
    first = history(mixed, 0, 48, limit=1)
    assert first["more"] and first["coverage"]["length_s"] == 48 * 3600
    assert "coverage" not in history(mixed, 0, 48, limit=1, cursor=first["next"])


def test_a_period_at_the_end_of_time_is_answered(mixed):
    for since, until in (("0001-01-01T00:00:00Z", "9999-12-31T23:59:59Z"), ("9999-12-31T00:00:00Z",) * 2):
        assert mixed.get("/api/history", since=since, until=until).json()["coverage"]["state"] in ("unknown", "partly")


def test_a_list_is_known_only_while_all_in_it_is_kept(site):
    """Spectra are kept for a week, so a list of everything from before is not whole where there is a radio."""
    site.running(10 * DAY)
    site.beats(0, 10 * DAY, sensor="wx")
    whole = Scope(EVERYTHING, others=True)
    assert coverage(site.core, at(0), at(DAY), at(10 * DAY), whole).times.state == "watched"
    site.beats(0, 10 * DAY, sensor="radio")
    site.put("rf.spectrum", 10 * DAY - 1, SPECTRUM, sensor="radio")
    whole = Scope(EVERYTHING, others=True)
    assert told(coverage(site.core, at(0), at(DAY), at(10 * DAY), whole).site) == [(0, DAY, "expired")]


def test_a_simulated_sensor_counts_only_where_there_is_no_real_one(site):
    site.running(48)
    site.beats(0, 5, sensor="sim", synthetic=True)
    site.put("weather.observation", 1, RAIN, sensor="sim", synthetic=True)
    everywhere = Scope(EVERYTHING, others=True)
    assert coverage(site.core, at(0), at(48), at(48), everywhere).times.state == "watched"
    alone = Scope(("weather.",), others=True)
    assert told(coverage(site.core, at(0), at(48), at(48), alone).site) == [(0, 5, "watched"), (5, 48, "not_heard")]


def test_a_real_radio_does_not_stand_for_a_simulated_camera(site):
    """As after a first run with a real radio: the history says of the time what the summary says."""
    site.beats(0, 20, synthetic=True)
    site.describe(0, synthetic=True)
    site.beats(0, 48, sensor="radio")
    site.put("rf.band_power", 1, BAND, sensor="radio")
    site.look(48)
    whole = coverage(site.core, at(0), at(48), at(48), Scope(EVERYTHING, others=True))
    assert ("n1", "porch", "not_heard") in gaps(whole.as_json()) and set(whole.sensors) == {
        ("n1", "porch"), ("n1", "radio")}
    assert told(whole.site) == site.told(0, 48) == [(0, 20, "watched"), (20, 48, "not_heard")]


@pytest.mark.parametrize("role", ["admin", "viewer"])
def test_a_radio_of_which_readings_are_refused_is_not_left_out(served, role):
    """What the edge or core says of a refusal comes under the name of the sensor, as the newest thing from it."""
    s = served
    for radio in ("radio-a", "radio-b", "radio-c"):
        s.beats(0, 47, sensor=radio)
    for radio in ("radio-a", "radio-b"):
        s.put("rf.band_power", 24.5, BAND, sensor=radio)
    for hour, radio in ((30, "radio-a"), (31, "radio-c")):  # radio-c never got a reading through
        s.put("audit.privacy_drop", hour, {"reason": "unregistered_event_type", "dropped_event_id": "ab" * 16,
                                           "dropped_event_type": "rf.band_power"}, sensor=radio)
    s.at(47)
    why = "refused" if role == "admin" else "other"
    want = {("n1", "radio-a", why), ("n1", "radio-c", why)}
    for c in (s.get("/api/rf", role, hours=24).json()["coverage"], history(s, 24, 47, role, type="rf.band_power")[
            "coverage"]):
        assert gaps(c) == want and c["unknown_s"] == 23 * 3600 and len(c["sensors"]) == 3
    one = history(s, 24, 47, role, type="rf.band_power", sensor="radio-a")["coverage"]
    assert gaps(one) == {("n1", "radio-a", why)}
    assert history(s, 24, 47, role, type="weather.observation")["coverage"]["sensors"] == []


def test_a_sensor_of_a_forgotten_node_is_missing_no_longer(site):
    site.running(48)
    site.beats(0, 5, sensor="wx", node="n2")
    site.put("weather.observation", 1, RAIN, sensor="wx", node="n2")
    Attention(site.core).forget("n2", at(20), "ann")
    got = coverage(site.core, at(0), at(48), at(48), Scope(("weather.",), others=True))
    assert told(got.site) == [(0, 5, "watched"), (5, 20, "not_heard"), (20, 48, "no_camera")]


# -- what a viewer must not learn ------------------------------------------------------------------------------------
def test_a_forgotten_node_looks_to_a_viewer_like_none(mixed):
    mixed.beats(0, 20, sensor="spare", node="n3")
    mixed.describe(0, sensor="spare", node="n3")
    mixed.look(48)
    for node in ("n2", "n3"):
        Attention(mixed.core).forget(node, at(48), "ann")
    for sensor in ("door", "spare"):
        one, two = (json.dumps(history(mixed, 0, 47, "viewer", sensor=name)["coverage"]) for name in (sensor, "typo"))
        assert one == two and sensor not in one
    named = Scope(("contact.",), sensors=(("n2", "door"), ("n1", "typo")), viewer_zones=())
    assert coverage(mixed.core, at(0), at(47), at(48), named).sensors == {}
    whole = json.dumps(history(mixed, 0, 47, "viewer")["coverage"])
    assert "n2" not in whole and "n3" not in whole
    assert "n2" in json.dumps(history(mixed, 0, 47)["coverage"])


def test_a_viewer_is_not_told_of_a_zone_or_a_type_that_is_hidden():
    def answers(*hidden):
        s = Site()
        s.running(48, "Porch")
        for sensor in ("door", "home"):
            s.beats(0, 20, sensor=sensor)
        s.put("gps.fix", 0.5, {"fix": "3d"}, sensor="door")
        for kind, meta, zone in hidden:
            s.put(kind, 1, meta, sensor="home" if kind.startswith("presence") else "door", zone=zone)
        shown = (("n1", "porch", "Porch"),)
        out = [json.dumps(coverage(s.core, at(0), at(48), at(48), Scope(
            types or EVERYTHING, others=True, zone=zone, viewer_zones=shown)).as_json())
            for types in (None, ("contact.state",), ("presence.enrolled_device",), ("sensor.zones",))
            for zone in (None, "Cellar")]
        s.core.close()
        return out
    assert answers() == answers(("contact.state", {"name": "x", "open": True}, "Cellar"),
                                ("presence.enrolled_device", {"enrollment_ref": "tablet", "present": True}, None))


# -- the export ------------------------------------------------------------------------------------------------------
def export(site, since, until, **params):
    return site.get("/api/export", since=stamp(since), until=stamp(until), **params)


@pytest.fixture
def exported(served):
    served.beats(0, 10)
    served.beats(13, 48)
    served.describe(0, "Drive")
    served.describe(20, "Drive", shapes={"Drive": WIDER})
    for hour in (2, 30):
        served.car(hour, "Drive")
    served.look(48)
    served.at(48)
    return served


@pytest.mark.parametrize("form", ["csv", "jsonl"])
def test_a_file_begins_with_the_rows_only_if_asked(exported, form):
    plain, rows = (export(exported, 1, 47, format=form, type=CAR, **more).text for more in ({}, {"coverage": "rows"}))
    assert "coverage" not in plain and rows != plain
    lines, more = plain.splitlines(keepends=True), rows.splitlines(keepends=True)
    head = 1 if form == "csv" else 0
    assert more[:head] == lines[:head] and more[head + 3:] == lines[head:], "the events are byte for byte the same"
    assert len(lines) - head == 2


def test_what_the_rows_say(exported):
    answer = export(exported, 1, 47, format="csv", coverage="rows", type=CAR, tz="Europe/Berlin")
    assert answer.headers["x-signalweave-coverage"] == "partly; watched_s=154800; length_s=165600"
    summary, gap, change, *events = csv.DictReader(io.StringIO(answer.text))
    assert [r["event_type"] for r in (summary, gap, change)] == ["coverage.summary", "coverage.gap", "coverage.change"]
    assert {r["data"] for r in (summary, gap, change)} == {"coverage"} and {r["data"] for r in events} == {"real"}
    said = json.loads(summary["metadata"])
    assert (summary["time_utc"], summary["time_local"]) == (stamp(1), "2026-12-01 02:00:00+01:00")
    assert said["until"] == stamp(47) and said["timezone"] == "Europe/Berlin" and said["state"] == "partly"
    assert said["filters"] == {"type": CAR, "node": None, "sensor": None, "zone": None, "source": "all"}
    assert gap["time_utc"] == stamp(10) and gap["sensor_id"] == "porch"
    assert json.loads(gap["metadata"]) == {"until": stamp(13), "state": "not_watched", "reason": "silent"}
    assert (change["time_utc"], change["zone"]) == (stamp(20), "Drive")
    assert json.loads(change["metadata"]) == {"what": "zone_shape", "after": stamp(0)}


def test_an_empty_export_still_says_that_nobody_watched(exported):
    assert export(exported, 10.5, 12, type=CAR).text == ""
    answer = export(exported, 10.5, 12, type=CAR, coverage="rows")
    kinds = [json.loads(line)["event_type"] for line in answer.text.splitlines()]
    assert kinds == ["coverage.summary", "coverage.gap"]
    assert answer.headers["x-signalweave-coverage"] == "not_watched; watched_s=0; length_s=5400"


def test_the_audit_counts_the_events_and_not_the_rows(exported):
    export(exported, 1, 47, type=CAR, coverage="rows")
    [done] = [json.loads(d) for d, in exported.core.db.execute("SELECT detail FROM audit WHERE kind='data.exported'")]
    assert done["rows"] == 2 and done["complete"] is True


def test_every_gap_is_in_the_file_and_only_a_hundred_in_an_answer(served):
    for hour in range(120):
        served.beats(hour, hour + 0.5)
    served.describe(0)
    served.look(120)
    served.at(120)
    c = history(served, 0, 119, type=CAR)["coverage"]
    assert len(c["gaps"]) == 100 and c["gaps_more"] == 19
    assert export(served, 0, 119, type=CAR, coverage="rows").text.count("coverage.gap") == 119


def test_the_rows_pass_the_formula_guard():
    answer = {"since": stamp(0), "until": stamp(1), "changes": [
        {"at": stamp(0.5), "after": None, "node_id": "n1", "sensor_id": "porch", "what": "zone_added", "zone": "=1+1"}],
        "gaps": [{"from": stamp(0), "to": stamp(1), "state": "unknown", "reason": "other",
                  "sensors": [{"node_id": "@n1", "sensor_id": "-x"}]}],
        "notes": [{"from": stamp(0), "to": stamp(1), "what": "dark", "sensors": [
            {"node_id": "+n2", "sensor_id": "=y"}]}],
        **dict.fromkeys(("state", "length_s", "watched_s", "not_watched_s", "unknown_s", "some_s", "known_from",
                         "changes_from", "losses", "rule"))}
    text = "".join(exporting.as_csv([exporting.coverage_rows(answer, {}, UTC)], UTC))
    _, gap, note, change = csv.DictReader(io.StringIO(text))
    assert (note["node_id"], note["sensor_id"]) == ("'+n2", "'=y")
    assert (gap["node_id"], gap["sensor_id"], change["zone"]) == ("'@n1", "'-x", "'=1+1")


def test_any_other_value_for_the_rows_is_refused(exported):
    with pytest.raises(Exception, match="422"):
        export(exported, 1, 47, coverage="yes")


# -- alerts ----------------------------------------------------------------------------------------------------------
def alerts(site, now, viewer=False):
    return AlertRules(site.core).current(at(now), ZoneInfo("UTC"), viewer=viewer, hidden=("presence.",))


def test_the_banners_say_whether_the_cameras_are_watched_now_if_a_rule_needs_them(site):
    site.running(5, "Drive")
    site.look(5)
    rules = AlertRules(site.core)
    assert "cameras_now" not in alerts(site, 5)
    rules.save(SYSTEM, at(5), at(5), "ann")
    rules.save({**RULE, "type": "contact.state"}, at(5), at(5), "ann")
    assert "cameras_now" not in alerts(site, 5), "no rule waits for something that a camera sees"
    rule = rules.save(RULE, at(5), at(5), "ann")["id"]
    assert alerts(site, 5)["cameras_now"] == "watched" and alerts(site, 5.5)["cameras_now"] == "unknown"
    site.health(5.5, "failed")
    assert alerts(site, 5.6)["cameras_now"] == "not_watched"
    rules.save({**RULE, "enabled": False}, at(5), at(5), "ann", rule)
    assert "cameras_now" not in alerts(site, 5)


def test_a_viewer_is_not_told_that_there_is_a_rule_for_a_hidden_zone(site):
    site.running(5, "Drive")
    site.describe(5, "Drive")
    AlertRules(site.core).save({**RULE, "zone": "Drive"}, at(5), at(5), "ann")
    assert "cameras_now" in alerts(site, 5, viewer=True)
    site.beats(5 + 1 / 12, 8)
    for hour in (6, 7, 8):
        site.describe(hour)  # the zone is masked, or gone
    assert "cameras_now" in alerts(site, 8) and "cameras_now" not in alerts(site, 8, viewer=True)
    past = AlertRules(site.core).past(at(0), at(8), ZoneInfo("UTC"), viewer=True, hidden=("presence.",))
    assert past["rules"] == [] and "coverage" not in past


def test_an_open_page_does_not_read_it_every_time(served, monkeypatch):
    served.running(5)
    AlertRules(served.core).save(RULE, at(5), at(5), "ann")
    served.at(5)
    asked = []
    real = rules_module.coverage
    monkeypatch.setattr(rules_module, "coverage", lambda *a: asked.append(1) or real(*a))
    assert {served.get("/api/alerts").json()["cameras_now"] for _ in range(5)} == {"watched"} and len(asked) == 1


def test_the_history_of_alerts_says_what_was_watched_for_its_rules(served):
    served.beats(0, 30)
    served.describe(0, "Drive")
    served.beats(0, 48, sensor="yard")
    served.describe(0, "Yard", sensor="yard")
    served.describe(30, "Drive")
    served.describe(47.5, "Yard", sensor="yard")
    served.look(48)
    served.at(48)
    rules = AlertRules(served.core)
    rules.save(SYSTEM, at(48), at(48), "ann")
    assert "coverage" not in served.get("/api/alerts/history").json()
    first = rules.save({**RULE, "zone": "Yard"}, at(48), at(48), "ann")["id"]
    assert gaps(served.get("/api/alerts/history", days=2).json()["coverage"]) == set()
    rules.save({**RULE, "zone": "Drive"}, at(48), at(48), "ann")
    c = served.get("/api/alerts/history", days=2).json()["coverage"]
    assert gaps(c) == {("n1", "porch", "not_heard")} and c["since"] == stamp(DAY)
    rules.remove(first, at(48), "ann")


# -- messages that are sent --------------------------------------------------------------------------------------------
class Sent:
    def __init__(self, site, **kw):
        self.site, self.now, self.bodies, self.answer = site, at(5), [], (None, 200)
        rules, settings = AlertRules(site.core), delivery.Settings(site.core)
        rule = rules.save({**RULE, **kw}, self.now, self.now, "ann")["id"]
        self.form = "json"
        settings.save({"address": "http://192.168.1.20/x", "token": None, "format": "json", "enabled": True,
                       "version": None}, self.now, "ann")
        settings.choose(rule, True, self.now, "ann")
        self.sender = delivery.Sender(lambda: site.core, ZoneInfo("Europe/Berlin"), send=self.send,
                                      wall=lambda: self.now, clock=lambda: (self.now - at(0)).total_seconds())
        self.sender._reached[("192.168.1.20", 80)] = float("-inf")  # it has been there for long

    def send(self, conf, make):
        body = make()
        if body is None:
            return "nothing", None
        self.bodies.append(json.loads(body))
        return self.answer

    def look(self, now):
        self.now = at(now)
        self.sender.tick()
        return self.bodies[-1]


def test_a_message_says_since_when_and_whether_it_was_watched(site):
    site.running(5, "Drive")
    sent = Sent(site)
    site.beats(5 + 1 / 12, 6)
    site.car(5.5)
    [alert] = sent.look(6)["alerts"]
    assert (alert["count"], alert["coverage_since"], alert["coverage"]) == (1, stamp(5), "watched")
    assert not {"rule", "begun", "since"} & set(alert)
    site.beats(8, 9)
    site.car(8.5)
    site.car(5.75, came=8.6)  # it was late: the message is about that time too
    [alert] = sent.look(9)["alerts"]
    assert (alert["count"], alert["coverage_since"], alert["coverage"]) == (2, stamp(5.75), "partly")


def test_a_message_does_not_say_that_its_count_is_all_since_a_time(site):
    """What came in quiet hours, or was told before, is not in the count. So the time is only that of the coverage."""
    site.running(5, "Drive")
    sent = Sent(site)
    rules = AlertRules(site.core)
    rules.set_quiet({"start": 22 * 60, "end": 6 * 60}, at(5), "ann")  # Berlin: from 21:00 to 05:00 UTC
    site.beats(5 + 1 / 12, 30)
    site.car(20)
    assert sent.look(20.2)["alerts"][0]["count"] == 1
    for hour in (22, 24, 26):
        site.car(hour)
    site.car(29.5)
    [alert] = sent.look(29.7)["alerts"]
    assert (alert["count"], alert["coverage"]) == (1, "watched") and parse_ts(alert["coverage_since"]) < at(22)
    assert "since" not in delivery.message({"format": "text"}, [alert], ZoneInfo("UTC")).decode()


def test_the_id_of_a_message_does_not_change_with_what_was_watched(site):
    site.running(5, "Drive")
    sent = Sent(site)
    site.car(5.5)
    sent.answer = ("timeout", None)
    first = sent.look(6)
    assert first["alerts"][0]["coverage"] == "unknown"
    site.beats(5 + 1 / 12, 6.2, came=6.1)  # the reports of that time arrive
    assert sent.look(6.16) is first  # it takes connections again: nothing is sent for 2 minutes
    again = sent.look(6.2)
    assert len(sent.bodies) == 2 and again["alerts"][0]["coverage"] == "watched" and again["id"] == first["id"]


def test_the_receiver_is_told_what_a_viewer_is(site):
    """A zone was redrawn and a node lost events: neither is in the message, and a masked zone is not told apart."""
    site.running(5, "Drive")
    sent = Sent(site)
    site.beats(5 + 1 / 12, 6)
    site.car(5.5)
    seen = []
    real = delivery.coverage
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(delivery, "coverage", lambda *a: seen.append(a[-1]) or real(*a))
        sent.look(6)
    assert [s.viewer_zones for s in seen] == [tuple(sorted(AlertRules(site.core).zones_shown(at(6))))]


def test_the_words_of_a_message():
    alert = {"kind": "activity", "type": CAR, "zones": ["Porch"], "count": 2, "simulated": 0, "latest": stamp(20.5),
             "coverage_since": stamp(19.9), "coverage": "watched"}

    def text(**change):
        return delivery.message({"format": "text"}, [{**alert, **change}], ZoneInfo("Europe/Berlin")).decode()
    first = "Vehicle arrived in Porch: 2, latest at 21:30 on 2026-12-01"
    assert text() == text(coverage_since=stamp(-3)) == first
    more = "\nThere may have been more: not every {} is known to have been watching since 20:54 on 2026-12-01."
    for state in ("partly", "not_watched", "unknown"):
        assert text(coverage=state) == first + more.format("camera")
    assert text(type="contact.state", coverage="partly").endswith(more.format("sensor"))


# -- the walk test -----------------------------------------------------------------------------------------------------
def walk(site, start, now, zones=("Drive", "Porch")):
    tests = WalkTests(site.core)
    if start is not None:
        tests.start("n1", "porch", list(zones), at(start), "ann")
    [one] = tests.results(at(now), {("n1", "porch"): list(zones)})
    return {z["zone"]: z for z in one["zones"]}


def test_a_walk_past_a_camera_that_was_not_watching_says_so(site):
    site.running(5, "Drive", "Porch")
    assert {z["text"] for z in walk(site, 5, 5).values()} == {NOT_SEEN}
    site.car(5.02, "Drive")
    assert [z["text"] for z in walk(site, None, 5.05).values()] == [SEEN, NOT_SEEN]
    site.health(5.06, "failed")
    zones = walk(site, 5.1, 5.15)
    assert {z["text"] for z in zones.values()} == {NOT_WATCHED} and "fix" not in zones["Porch"]
    over = walk(site, None, 5.3)
    assert "Needs attention" in over["Porch"]["fix"] and "no working camera" in over["Porch"]["what"]


def test_a_zone_that_was_redrawn_during_the_walk_says_so(site):
    site.running(5, "Drive", "Porch")
    walk(site, 5, 5)
    site.beats(5 + 1 / 12, 7)
    site.describe(5.05, "Drive", "Porch", shapes={"Drive": WIDER, "Porch": SQUARE})
    site.look(6)
    zones = walk(site, None, 6)
    assert zones["Drive"]["text"] == f"{NOT_SEEN}. {REDRAWN}" and zones["Porch"]["text"] == NOT_SEEN
    walk(site, 6, 6)
    site.describe(6.5, "Drive", "Porch", shapes={"Drive": WIDER})
    site.look(7)
    assert walk(site, None, 7)["Drive"]["text"] == NOT_SEEN, "a change from before the walk is none"
    site.beats(7 + 1 / 12, 9)
    site.describe(7.5, "Drive", "Porch")
    walk(site, 7.505, 7.6)  # half a minute before a walk is before it too
    site.describe(8, "Drive", "Porch")
    site.look(9)
    assert walk(site, None, 9)["Drive"]["text"] == NOT_SEEN


# -- the radio page, the rain ----------------------------------------------------------------------------------------
def test_the_radio_page_says_when_the_radios_listened(served):
    served.running(48)
    served.beats(0, 40, sensor="radio")
    served.put("rf.band_power", 1, BAND, sensor="radio")
    served.at(48)
    out = served.get("/api/rf", hours=24).json()
    assert out["band_power"] == {}, "it sent nothing in the last day, and is named all the same"
    assert gaps(out["coverage"]) == {("n1", "radio", "not_heard")} and out["coverage"]["since"] == stamp(DAY)
    assert served.get("/api/rf", hours=24, source="simulated").json()["coverage"]["sensors"] == []
    Attention(served.core).forget("n1", at(48), "ann")
    assert "radio" not in json.dumps(served.get("/api/rf", "viewer").json()["coverage"])


def test_the_rain_comparison_says_how_many_days_it_compared():
    daily = {f"2026-12-0{n}": n for n in range(1, 8)}
    rain = {"2026-12-01": (4, 4), "2026-12-02": (4, 0), "2026-12-03": (4, 0), "2026-12-04": (0, 0),
            "2026-11-30": (4, 0)}
    out = weather_effect_by_day(daily, rain, skip={"2026-12-03"})
    assert (out["days_compared"], out["days_left_out"]) == (2, 5)


# -- Home Assistant, the metrics --------------------------------------------------------------------------------------
def states(site, now, tz="UTC"):
    sent = homeassistant.messages(site.core, at(now), ZoneInfo(tz))
    return {t.rsplit("/", 1)[-1]: body for t, body in sent if t.startswith(homeassistant.PREFIX)}, dict(sent)


def test_home_assistant_is_told_unknown_and_not_zero_when_nobody_watched(site):
    site.running(20)
    seen, configs = states(site, 20)
    assert (seen["arrivals_today"], seen["arrivals_coverage"]) == ("0", "watched")
    assert states(site, 22)[0]["arrivals_coverage"] == "partly" and states(site, 22)[0]["arrivals_today"] == "0"
    seen, _ = states(site, DAY + 3)  # a new day, of which nothing was heard
    assert (seen["arrivals_today"], seen["arrivals_coverage"]) == ("None", "unknown")
    site.beats(DAY + 5, DAY + 6)
    seen, _ = states(site, DAY + 6)
    assert (seen["arrivals_today"], seen["arrivals_coverage"]) == ("0", "partly")
    for key in ("sensor/signalweave_arrivals_today", "sensor/signalweave_arrivals_coverage",
                "binary_sensor/signalweave_needs_attention"):
        assert json.loads(configs[f"homeassistant/{key}/config"])["expire_after"] == 600


def test_home_assistant_counts_what_came_also_if_the_camera_is_not_known_to_have_watched(site):
    site.running(20)
    site.car(DAY + 1)
    assert states(site, DAY + 2)[0]["arrivals_today"] == "1"


def test_home_assistant_goes_by_the_day_of_the_site(site):
    site.running(23)
    assert states(site, DAY + 3, "America/New_York")[0]["arrivals_today"] == "0", "still the first there"
    assert states(site, DAY + 3)[0]["arrivals_today"] == "None"


def test_a_simulated_camera_is_no_reason_to_send_a_zero(site):
    site.beats(0, 20, synthetic=True)
    site.describe(0, synthetic=True)
    site.look(20)
    assert states(site, 20)[0]["arrivals_today"] == "None"


def test_the_metrics_have_the_coverage_of_a_day(served):
    served.running(30)
    served.beats(0, 5, sensor="sim-cam", synthetic=True)
    served.look(48)
    served.at(48)
    lines = served.get("/metrics").text.splitlines()
    got = {line.split("\"")[1]: int(line.split()[-1]) for line in lines
           if line.startswith("signalweave_coverage_seconds{")}
    assert got == {"watched": 6 * 3600, "not_watched": 0, "unknown": 18 * 3600}
    [text] = [line for line in lines if line.startswith("# HELP signalweave_events ")]
    assert "not activity" in text and lines.index(text) < min(
        i for i, line in enumerate(lines) if line.startswith("signalweave_events{"))


def test_a_removed_camera_no_longer_makes_the_word_uncertain(site):
    site.running(5)
    site.beats(0, 1, sensor="old")
    site.describe(0, sensor="old")
    site.look(5)
    AlertRules(site.core).save(RULE, at(5), at(5), "ann")
    assert alerts(site, 5)["cameras_now"] == "unknown"
    cameras.remove(site.core, "n1", "old", None, at(5), "ann")
    assert alerts(site, 5)["cameras_now"] == "watched"


# -- each answer goes by the sensors and types it is made of, and by nothing else -----------------------------------
SPECTRUM_ADAPTER = {"adapter": "spectrum", "version": "1.0", "synthetic": False, "vision_events": False,
                    "vehicle_events": False}


def describes(site, when, name, sensor, **kw):
    site.put("sensor.adapter", when, {**SPECTRUM_ADAPTER, "adapter": name}, sensor=sensor, **kw)


@pytest.mark.parametrize("role", ["admin", "viewer"])
def test_another_radio_changes_nothing_in_a_list_of_a_camera(served, role):
    """Also one of a node that was forgotten: spectra are kept for a week, what a camera saw for three months."""
    s = served
    s.running(12 * DAY)
    s.at(12 * DAY)
    before = [history(s, DAY, 2 * DAY, role, **by)["coverage"] for by in ({"sensor": "porch"}, {"node": "n1"}, {})]
    assert before[0]["state"] == "watched"
    s.beats(0, 12 * DAY, sensor="radio", node="n2")
    s.put("rf.spectrum", 12 * DAY - 1, SPECTRUM, sensor="radio", node="n2")
    s.put("rf.band_power", 12 * DAY - 1, BAND, sensor="radio", node="n2")
    s.look(12 * DAY)
    for forgotten in (False, True):
        if forgotten:
            Attention(s.core).forget("n2", at(12 * DAY), "ann")
        one, node, whole = (history(s, DAY, 2 * DAY, role, **by)["coverage"]
                            for by in ({"sensor": "porch"}, {"node": "n1"}, {}))
        assert [one, node] == before[:2]
        if forgotten and role == "viewer":
            assert whole == before[2]
        else:
            assert gaps(whole) == {("n2", "radio", "expired")}
            assert whole["known_from"] == stamp(5 * DAY + (role == "viewer"))
    header = export(s, DAY, 2 * DAY, sensor="porch").headers["x-signalweave-coverage"]
    assert header == "watched; watched_s=86400; length_s=86400"


def test_a_radio_that_came_yesterday_does_not_cut_the_list_of_last_week(site):
    site.running(12 * DAY)
    site.beats(11 * DAY, 12 * DAY, sensor="radio")
    site.put("rf.spectrum", 11 * DAY, SPECTRUM, sensor="radio")
    got = coverage(site.core, at(DAY), at(12 * DAY), at(12 * DAY), Scope(EVERYTHING, others=True))
    assert got.known_from is None and got.times.state == "watched" and len(got.sensors) == 2


def test_a_deletion_of_readings_leaves_a_list_of_a_camera_as_it_is(site):
    site.running(48)
    for hour in (10, 30):
        site.beats(hour, hour + 1, sensor="radio")
        site.put("rf.band_power", hour, BAND, sensor="radio")
    assert site.core.delete_events(at(48), "ann", since=stamp(9), until=stamp(12), prefix="rf.")
    camera, radio = (coverage(site.core, at(0), at(48), at(48), Scope(EVERYTHING, others=True, sensor=name))
                     for name in ("porch", "radio"))
    assert camera.times.state == "watched" and "deleted" in {g.reason for g in radio.gaps}


def test_what_a_radio_sent_is_deleted_also_if_nothing_is_left_that_tells_what_it_was(site):
    site.running(48)
    site.beats(0, 48, sensor="radio")
    site.put("rf.band_power", 10, BAND, sensor="radio")
    assert site.core.delete_events(at(48), "ann", since=stamp(9), until=stamp(12), prefix="rf.") == 1
    got = coverage(site.core, at(0), at(48), at(48), Scope(EVERYTHING, others=True))
    assert gaps(got.as_json()) == {("n1", "radio", "deleted")}


@pytest.mark.parametrize("days", [{"short": 5}, {"standard": 90}, {"standard": 60, "short": 3}])
def test_a_reported_status_does_not_change_what_is_known_of_the_radios(served, days):
    """What a node says of itself is for operators, and comes from another node here: so do its health reports."""
    s = served
    s.beats(0, 48, sensor="radio")
    s.put("rf.band_power", 47, BAND, sensor="radio")
    s.at(48)
    s.core.set_retention(days, at(47), "ann")
    first = {role: s.get("/api/rf", role, hours=24).json()["coverage"] for role in ("viewer", "admin")}
    assert first["viewer"]["state"] == first["admin"]["state"] == "watched", "nothing can have been removed"
    s.put("node.status", 1, {"remote_settings": False, "commands_refused": 0}, sensor="n2-supervisor", node="n2")
    s.beats(30, 48, sensor="wx", node="n2")
    s.put("weather.observation", 31, RAIN, sensor="wx", node="n2")
    assert {role: s.get("/api/rf", role, hours=24).json()["coverage"] for role in first} == first


def test_a_sweep_of_what_is_hidden_does_not_tell_a_viewer_that_there_was_something():
    def site_with(*zones):
        s = Site()
        s.beats(6 * DAY, 20 * DAY)
        s.describe(19 * DAY, "Drive")
        s.look(20 * DAY)
        for zone in zones:
            s.car(DAY, zone)
        s.core.set_retention({"standard": 15}, at(20 * DAY), "ann")
        assert s.core.apply_retention(at(20 * DAY)) == len(zones)
        s.core.set_retention({"standard": 90}, at(20 * DAY + 1), "ann")
        return s

    shown = (("n1", "porch", "Drive"),)
    one, two = (site_with(*zones) for zones in (("Porch",), ()))
    assert one.ask(0, 20 * DAY, viewer_zones=shown).as_json() == two.ask(0, 20 * DAY, viewer_zones=shown).as_json()
    for s in (one, two):
        assert s.ask(0, 20 * DAY, viewer_zones=shown).known_from == at(5 * DAY + 2), "as if it had been swept then"
        s.core.close()


def test_a_setting_from_before_the_oldest_record_may_have_been_any(site):
    """A record says what the setting was before, so that a change does not cost a site with a pruned log its past."""
    site.running(10 * DAY)
    site.core.set_retention({"standard": 80}, at(10 * DAY), "ann")
    with site.core.db:
        site.core.db.execute(site.core.storage.upsert_setting_sql, ("audit_anchor", "x"))
        site.core.db.execute(site.core.storage.upsert_setting_sql, ("audit_from", f"x {stamp(-DAY)}"))
    assert site.ask(0, 10 * DAY, viewer_zones=()).known_from is None
    with site.core.db:
        [(detail,)] = site.core.db.execute("SELECT detail FROM audit WHERE kind='retention.changed'").fetchall()
        old = {k: v for k, v in json.loads(detail).items() if k != "was"}
        site.core.db.execute("UPDATE audit SET detail=? WHERE kind='retention.changed'", (json.dumps(old),))
    assert site.ask(0, 10 * DAY, viewer_zones=()).known_from == at(9 * DAY + 1)
    assert site.ask(0, 10 * DAY).known_from is None, "no sweep removed anything"


@pytest.mark.parametrize("role", ["admin", "viewer"])
@pytest.mark.parametrize("says", ["spectrum", "some-plugin", None])
def test_a_radio_that_failed_before_its_first_reading_is_missing(served, role, says):
    s = served
    s.running(48)
    s.beats(0, 48, sensor="radio")
    s.put("rf.band_power", 47, BAND, sensor="radio")
    if says:
        describes(s, 47, says, "radio-b")
    s.health(47.1, "ok", started=True, sensor="radio-b")
    s.health(47.2, "failed", sensor="radio-b")
    s.look(48)
    s.at(48)
    c = s.get("/api/rf", role, hours=1).json()["coverage"]
    assert ("n1", "radio-b", "failed") in gaps(c) and c["state"] == "partly" and c["now"] == "not_watched"
    assert s.get("/api/summary", role, days=1).json()["coverage"]["now"] == ("watched" if says else "unknown")


@pytest.mark.parametrize("role", ["admin", "viewer"])
def test_a_sensor_that_may_be_a_radio_is_no_proof_that_one_listened(served, role):
    s = served
    s.beats(0, 48, sensor="door")
    describes(s, 1, "some-plugin", "door")
    s.at(48)
    c = s.get("/api/rf", role).json()["coverage"]
    assert c["state"] == "unknown" and {g["reason"] for g in c["gaps"]} == {"no_camera"} and c["sensors"] == []
    s.beats(0, 40, sensor="sim", synthetic=True)
    s.put("rf.band_power", 39, BAND, sensor="sim", synthetic=True)
    assert gaps(s.get("/api/rf", role).json()["coverage"]) == {("n1", "sim", "not_heard")}, "nor does it replace one"


@pytest.mark.parametrize("name", ["gpsd", "sim-weather", "presence", "camera"])
def test_a_sensor_that_says_it_is_something_else_is_no_radio(served, name):
    served.beats(0, 48, sensor="radio")
    served.put("rf.band_power", 47, BAND, sensor="radio")
    describes(served, 47, name, "other")
    served.health(47.2, "failed", sensor="other")
    served.at(48)
    assert served.get("/api/rf", "viewer").json()["coverage"]["state"] == "watched"


def test_the_names_of_the_adapters_are_those_they_give_themselves():
    pytest.importorskip("numpy")
    from signalweave_edge.config import _registry
    kinds = {name: importlib.import_module(lazy._module) for name, lazy in _registry().items() if name != "isolated"}
    names = {getattr(module, _registry()[kind]._name).adapter_name for kind, module in kinds.items()}
    assert names == ADAPTERS.keys()


@pytest.mark.parametrize("viewer", [False, True])
def test_a_rule_for_simulated_data_keeps_its_own_camera(site, viewer):
    """A real camera that watches does not stand for the simulated one that another rule waits for."""
    site.running(48)
    site.beats(0, 40, sensor="sim", synthetic=True)
    site.describe(0, sensor="sim", synthetic=True)
    site.look(48)
    rules = AlertRules(site.core)

    def seen():
        told = rules.past(at(24), at(48), ZoneInfo("UTC"), viewer=viewer, hidden=("presence.",))["coverage"]
        assert told["watched_s"] + told["not_watched_s"] + told["unknown_s"] == told["length_s"]
        return alerts(site, 48, viewer)["cameras_now"], told["state"], gaps(told), len(told["sensors"])

    rules.save({**RULE, "source": "simulated"}, at(48), at(48), "ann")
    assert seen() == ("unknown", "partly", {("n1", "sim", "not_heard")}, 1)
    rules.save({**RULE, "type": "vision.motion.detected", "source": "real"}, at(48), at(48), "ann")
    assert seen() == ("unknown", "partly", {("n1", "sim", "not_heard")}, 2)
    rules.save(RULE, at(48), at(48), "ann")
    assert seen() == ("unknown", "partly", {("n1", "sim", "not_heard")}, 2)


@pytest.mark.parametrize("viewer", [False, True])
def test_a_real_camera_of_another_zone_does_not_stand_for_the_simulated_one(site, viewer):
    site.running(48, "Drive")
    site.describe(48, "Drive")
    site.beats(0, 48, sensor="sim", synthetic=True)
    for hour in (0, 48):
        site.describe(hour, "Gate", sensor="sim", synthetic=True)
    site.look(48)
    rules = AlertRules(site.core)
    rules.save({**RULE, "zone": "Drive", "source": "real"}, at(48), at(48), "ann")
    rules.save({**RULE, "zone": "Gate"}, at(48), at(48), "ann")
    assert alerts(site, 48, viewer)["cameras_now"] == "watched"
    told = rules.past(at(24), at(48), ZoneInfo("UTC"), viewer=viewer, hidden=("presence.",))["coverage"]
    assert (told["state"], gaps(told)) == ("watched", set())
    both = {**RULE, "zone": "Drive"}
    rules.save(both, at(48), at(48), "ann")  # there the real one watches, and the simulated one is not asked
    assert alerts(site, 48, viewer)["cameras_now"] == "watched"


def test_a_simulated_camera_does_not_hide_a_real_one_that_has_not_said_what_it_sees(site):
    site.beats(0, 47)
    site.car(1, "Drive")
    site.health(47.5, "failed")
    site.beats(0, 48, sensor="sim", synthetic=True)
    for hour in (0, 48):
        site.describe(hour, "Drive", "Gate", sensor="sim", synthetic=True)
    site.look(48)
    for zone in ("Drive", "Gate"):
        assert site.ask(0, 48, zone=zone).times.state != "watched", zone
    AlertRules(site.core).save({**RULE, "zone": "Drive"}, at(48), at(48), "ann")
    assert alerts(site, 48)["cameras_now"] != "watched"


def test_the_summary_of_a_zone_says_what_its_history_says(site):
    """One real camera saw Gate until it was masked, and one never did: a simulated one names both zones."""
    site.running(48, "Gate", "Drive")
    for hour in (24, 25, 48):
        site.describe(hour, "Drive")
        site.look(hour)
    site.beats(0, 48, sensor="sim", synthetic=True)
    site.describe(0, "Gate", "Yard", sensor="sim", synthetic=True)
    site.look(48)
    whole = site.ask(24, 48)
    assert whole.zones.keys() == {"Gate", "Drive"}  # those of the real one, while there is one
    for zone, stretches in whole.zones.items():
        assert stretches == site.ask(24, 48, zone=zone).site, zone
    states = {zone: site.ask(26, 48, zone=zone).times.state for zone in ("Gate", "Drive", "Yard")}
    assert states == {"Gate": "unknown", "Drive": "watched", "Yard": "watched"}


def test_a_viewer_is_not_told_when_a_masked_camera_was_first_described(site):
    """Core takes note of a first description once something later came, which may be for operators only."""
    site.beats(0, 5)
    site.beats(0, 5, sensor="sim", synthetic=True)
    for hour in (0, 5):
        site.describe(hour, "Gate", sensor="sim", synthetic=True)
    AlertRules(site.core).save({**RULE, "zone": "Gate"}, at(5), at(5), "ann")
    site.look(5)
    before = alerts(site, 5, viewer=True)["cameras_now"]
    site.describe(1)
    site.look(5)
    [entry] = [e for e in cameras.load(site.core)["cameras"] if e["sensor"] == "porch"]
    assert entry["described"]
    # a viewer's figures of Gate come from the simulated camera alone, whatever the other one may be hiding
    assert before == alerts(site, 5, viewer=True)["cameras_now"] == "watched"


@pytest.mark.parametrize("viewer", [False, True])
def test_a_real_camera_whose_zone_reports_stopped_takes_nothing_from_another_zone(site, viewer):
    """It only ever saw Drive, and is healthy. A viewer is not shown Drive any more, but Gate as before."""
    site.running(48, "Drive")
    site.beats(0, 48, sensor="sim", synthetic=True)
    for hour in (0, 47.5, 48):
        site.describe(hour, "Gate", sensor="sim", synthetic=True)
    site.look(48)
    shown = AlertRules(site.core).zones_shown(at(48))
    assert {zone for _, _, zone in shown} == {"Gate"}
    AlertRules(site.core).save({**RULE, "zone": "Gate"}, at(48), at(48), "ann")
    assert alerts(site, 48, viewer)["cameras_now"] == "watched"
    scope = {"viewer_zones": tuple(sorted(shown))} if viewer else {}
    assert site.ask(47, 48, zone="Gate", **scope).times.seconds()["watched_s"] == 3600


def test_a_report_for_operators_only_changes_no_answer_about_a_simulated_camera(site):
    site.beats(0, 5)
    for hour in (0, 0.5):
        site.beats(hour, hour, sensor="sim", node="n2", synthetic=True)
    site.describe(1, "Gate", sensor="sim", node="n2", synthetic=True)
    AlertRules(site.core).save({**RULE, "zone": "Gate"}, at(5), at(5), "ann")

    def seen():
        site.look(1.9)  # an hour after its description that counts without a report
        told = AlertRules(site.core).past(at(0), at(5), ZoneInfo("UTC"), viewer=True, hidden=("presence.",))["coverage"]
        return alerts(site, 5, viewer=True)["cameras_now"], told
    before = seen()
    site.put("node.status", 1.2, {"remote_settings": True, "commands_refused": 0}, sensor="supervisor", node="n2",
             synthetic=True)
    site.describe(1.2, sensor="other", node="n2", synthetic=True)
    assert seen() == before
    [entry] = [e for e in cameras.load(site.core)["cameras"] if e["node"] == "n2"]
    assert not entry["described"]
    # a viewer may read this one, but not every viewer: one may see only some places (ADR-0041)
    site.beats(1.4, 1.4, sensor="other", node="n2", synthetic=True)
    assert seen() == before
    site.beats(1.4, 1.4, sensor="sim", node="n2", synthetic=True)
    site.look(1.9)
    assert next(e for e in cameras.load(site.core)["cameras"] if e["sensor"] == "sim")["described"]


@pytest.mark.parametrize("simulated", [False, True])
def test_a_viewer_does_not_learn_from_an_answer_that_a_node_reported_its_state(site, simulated):
    site.beats(0, 2 + 1 / 12, synthetic=simulated)
    site.describe(2.2, "Gate", synthetic=simulated)

    def seen():
        site.look(3)
        return site.ask(0, 3, viewer_zones=(("n1", "porch", "Gate"),), synthetic=simulated).site
    before = seen()
    site.put("node.status", 2.3, {"remote_settings": True, "commands_refused": 0}, sensor="n1-supervisor",
             synthetic=simulated)
    assert seen() == before
    site.beats(2.5, 2.5, synthetic=simulated)
    assert seen() != before


def test_zones_that_change_while_a_camera_fails_are_taken_with_its_next_description(site):
    """It sends no health then, and nothing else on its node does. Another camera that sees the zone is fine."""
    site.beats(0, 9, sensor="yard", node="n2")
    site.beats(0, 2.4)
    for hour in range(9):
        site.describe(hour, "Gate", sensor="yard", node="n2")
        site.describe(hour, *(("Drive",) if hour < 3 else ("Drive", "Gate")))
        site.look(hour + 0.1)
        if hour == 2:
            for late in (2.5, 2.6):
                site.health(late, "failed")
    got = site.ask(0, 8.05, zone="Gate")
    assert [(s.state, s.reason) for s in got.sensors["n1", "porch"]][-1] == ("not_watched", "failed")
    assert [e for e in cameras.load(site.core)["cameras"] if e["sensor"] == "porch"][0]["setup"]["zones"].keys() == {
        "Drive", "Gate"}


def test_the_last_change_of_a_camera_that_fell_silent(site):
    """Nothing of it comes after its description, and only another camera of the node goes on."""
    site.beats(0, 3)
    site.beats(0, 8, sensor="yard")
    for hour in range(3):
        site.describe(hour, "Drive")
    site.describe(3.01, "Drive", "Gate", version="2.0", vehicles=False)
    site.look(3.5)
    [entry] = [e for e in cameras.load(site.core)["cameras"] if e["sensor"] == "porch"]
    assert entry["setup"]["version"] == "1.0", "its connection may have dropped in the middle of one"
    site.look(4.2)
    got = site.ask(0, 8)
    assert {(c["sensor_id"], c["at"], c["what"]) for c in got.changes if c["after"]} == {
        ("porch", stamp(3.01), what) for what in ("zone_added", "software", "detector")}
    assert got.as_json()["not_watched_s"] > 0


def test_a_camera_that_was_failing_long_before_the_list_was_made_is_described(site):
    site.beats(0, 0.4)
    site.health(0.5, "failed")
    for hour in range(8 * 24, 9 * 24):
        site.describe(hour, "Drive")
    site.look(9 * 24)
    [entry] = cameras.load(site.core)["cameras"]
    assert entry["described"] and list(entry["setup"]["zones"]) == ["Drive"]


def test_a_report_of_the_same_instant_does_not_complete_a_description(site):
    """A node gives all reports of one round the same stamp, so zones of this one may still be on their way."""
    site.beats(0, 0.5)
    site.describe(1, "Drive")
    site.beats(1, 1)
    site.beats(1.02, 1.02, sensor="yard")  # nor does one of another camera
    site.look(1.1)
    assert not next(e for e in cameras.load(site.core)["cameras"] if e["sensor"] == "porch")["described"]
    site.beats(1.05, 1.05)
    site.look(1.2)
    assert next(e for e in cameras.load(site.core)["cameras"] if e["sensor"] == "porch")["described"]


def test_a_simulated_camera_does_not_hide_the_fault_of_a_real_one_that_a_viewer_is_shown(site):
    site.running(48, "Drive")
    site.beats(0, 48, sensor="sim", synthetic=True)
    for hour in (47.5, 48):
        site.describe(hour, "Drive")
        site.describe(hour, "Drive", sensor="sim", synthetic=True)
    site.health(48.01, "failed")
    site.look(48.1)
    shown = tuple(sorted(AlertRules(site.core).zones_shown(at(48.1))))
    assert ("n1", "porch", "Drive") in shown
    AlertRules(site.core).save({**RULE, "zone": "Drive"}, at(48.1), at(48.1), "ann")
    assert alerts(site, 48.1, viewer=True)["cameras_now"] == "not_watched"


def test_a_removed_simulated_camera_costs_the_summary_nothing(site, monkeypatch):
    site.running(48, *(f"z{n}" for n in range(12)))
    site.beats(0, 1, sensor="sim", synthetic=True)
    site.describe(0, "z1", sensor="sim", synthetic=True)
    site.look(48)
    readers = []
    real = coverage_module._Reader.read
    monkeypatch.setattr(coverage_module._Reader, "read", lambda self: readers.append(1) or real(self))
    assert len(site.ask(24, 48).zones) == 12 and len(readers) == 2  # one zone that it names
    cameras.remove(site.core, "n1", "sim", None, at(48), "ann")
    readers.clear()
    assert len(site.ask(49, 50).zones) == 12 and len(readers) == 1


def test_many_rules_read_the_audit_log_as_often_as_one(site, monkeypatch):
    site.running(48, "Drive")
    site.describe(48, *(f"z{n}" for n in range(12)))
    site.look(48)
    rules, counts = AlertRules(site.core), []
    asked = []

    def noted(name, real):
        return lambda *a: asked.append(name) or real(*a)
    for module, name in ((coverage_module, "_audit"), (coverage_module, "_kept_from"), (cameras, "setups")):
        monkeypatch.setattr(module, name, noted(name, getattr(module, name)))
    for n in range(12):
        rules.save({**RULE, "zone": f"z{n}"}, at(48), at(48), "ann")
        asked.clear()
        alerts(site, 48)
        counts.append(sorted(asked))
    assert counts[0] == counts[-1] == ["_audit", "_kept_from", "setups"]


def test_the_answers_for_several_rules_are_the_worst_of_each(site):
    """The zone of one rule was not reported for a time; the other rule needs the same camera and no zone."""
    site.beats(0, 10)
    site.beats(14, 48)
    both = ("Drive", "Porch")
    for hour, zones in ((0, both), (14, both), (20, both[:1]), (30, both)):
        site.describe(hour, *zones)
        site.look(hour + 0.1)
    site.describe(47.5, "Drive", "Porch")
    site.look(48)
    rules = AlertRules(site.core)
    rules.save({**RULE, "zone": "Porch"}, at(48), at(48), "ann")
    alone = rules.past(at(1), at(48), ZoneInfo("UTC"), viewer=False, hidden=())["coverage"]
    assert {g["reason"] for g in alone["gaps"]} == {"silent", "zone_not_reported"}
    rules.save(RULE, at(48), at(48), "ann")
    both = rules.past(at(1), at(48), ZoneInfo("UTC"), viewer=False, hidden=())["coverage"]
    assert {k: v for k, v in both.items() if k not in ("some_s", "changes")} == {
        k: v for k, v in alone.items() if k not in ("some_s", "changes")}
    assert both["some_s"] == 43 * 3600
