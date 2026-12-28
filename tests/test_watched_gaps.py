"""Places that did not yet say whether it was watching (ADR-0029): Home Assistant's vehicles present, the walk test,
the presence list, unrecognized devices, the timeline, the report's lost events and the changes beside alerts. All
made up."""
import csv
import io
from zoneinfo import ZoneInfo

from coverage_site import SQUARE, WIDER, at
from signalweave_core import homeassistant
from signalweave_core.alertrules import AlertRules
from signalweave_core.timeline import timeline
from signalweave_core.unrecognized import sightings
from signalweave_core.walktest import MAYBE_PARTLY, NOT_SEEN, PARTLY, WalkTests
from test_coverage_shown import CAR, RULE, served, site  # noqa: F401  (fixtures)

UTC = ZoneInfo("UTC")
LAN = {"sensor": "lan"}


def vehicles(site, now):  # noqa: F811
    return dict(homeassistant.messages(site.core, at(now), UTC))["signalweave/v1/state/vehicles_present"]


def lose(site, when, node="n1", n=3):  # noqa: F811
    site.put("node.status", when, {"remote_settings": False, "commands_refused": 0, "events_lost": n, "instance": 1},
             sensor=f"{node}-supervisor", node=node)


def test_home_assistant_is_not_told_of_no_vehicles_while_no_camera_watches(site):  # noqa: F811
    site.running(5, "Drive")
    assert vehicles(site, 5) == "0"
    assert vehicles(site, 6) == "None", "the camera is silent"
    site.health(6.1, "failed")
    assert vehicles(site, 6.1) == "None"
    site.health(6.2)
    site.car(6.25, "Drive")
    assert vehicles(site, 6.25) == "1"


def walk(site, start, now):  # noqa: F811
    tests = WalkTests(site.core)
    if start is not None:
        tests.start("n1", "porch", ["Drive", "Porch"], at(start), "ann")
    [one] = tests.results(at(now), {("n1", "porch"): ["Drive", "Porch"]})
    return [z["text"] for z in one["zones"]]


def test_a_walk_during_part_of_which_the_camera_was_not_watching_says_so(site):  # noqa: F811
    site.running(5, "Drive", "Porch")
    assert walk(site, 5, 5) == [NOT_SEEN, NOT_SEEN]
    assert walk(site, None, 5.2) == [NOT_SEEN, NOT_SEEN], "reports come every five minutes: the end is no gap"
    walk(site, 5.2, 5.2)
    site.health(5.23, "failed")
    site.health(5.25)
    assert walk(site, None, 5.4) == [f"{NOT_SEEN}. {PARTLY}"] * 2
    assert MAYBE_PARTLY != PARTLY


def said(site, when, count, **kw):  # noqa: F811
    site.put("presence.unrecognized", when, {"present": count > 0, "count": count}, **LAN, **kw)


def test_the_history_of_unrecognized_devices_says_when_its_sensor_was_not_reporting(site):  # noqa: F811
    site.beats(0, 5, **LAN)
    said(site, 1, 1)
    got = sightings(site.core, at(10), 24)
    assert got["coverage"]["state"] == "partly" and got["coverage"]["not_watched_s"] + got["coverage"]["unknown_s"] > 0
    later = sightings(site.core, at(40), 24)
    assert not later["stretches"] and later["coverage"]["some_s"] == 0, "a sensor that said nothing is missed"
    assert later["coverage"]["sensors"][0]["sensor_id"] == "lan"


def test_a_silent_presence_sensor_is_covered_though_it_never_answered(site):  # noqa: F811
    site.beats(0, 10, **LAN)
    said(site, 1, 0)
    site.beats(0, 0.2, sensor="lan", node="n2")
    site.put("sensor.adapter", 0, {"adapter": "presence", "version": "1.0", "synthetic": False}, sensor="lan",
             node="n2")
    got = sightings(site.core, at(10), 24)
    assert [s["node_id"] for s in got["coverage"]["sensors"]] == ["n1", "n2"]
    assert got["no_answer"] == [{"node_id": "n2", "sensor_id": "lan"}]
    assert any(s["node_id"] == "n2" for g in got["coverage"]["gaps"] for s in g["sensors"])


def test_a_presence_sensor_that_never_saw_a_stranger_is_on_record(site):  # noqa: F811
    site.beats(0, 1, **LAN)
    site.put("presence.enrolled_device", 0.5, {"enrollment_ref": "tablet", "present": True}, **LAN)
    got = sightings(site.core, at(10), 24)
    assert [s["sensor_id"] for s in got["coverage"]["sensors"]] == ["lan"]
    assert got["no_answer"] == [{"node_id": "n1", "sensor_id": "lan"}]


def test_a_stretch_does_not_go_on_over_a_fault_of_the_sensor(site):  # noqa: F811
    site.beats(0, 1, **LAN)
    said(site, 1, 1)
    site.health(1.02, "failed", **LAN)
    site.health(1.05, **LAN)
    said(site, 1.08, 1)
    said(site, 1.16, 1)
    got = sightings(site.core, at(1.2), 24)["stretches"]
    assert [(s["from"][11:16], s["to"][11:16]) for s in got] == [("01:04", "01:09"), ("01:00", "01:00")]


def test_the_presence_list_says_whether_its_sensor_still_reports(served):  # noqa: F811
    served.beats(0, 5, **LAN)
    served.put("presence.enrolled_device", 1, {"enrollment_ref": "tablet", "present": True}, **LAN)
    served.at(5)
    assert [(p["present"], p["watching"]) for p in served.get("/api/presence").json()] == [(True, "watched")]
    served.at(9)
    [gone] = served.get("/api/presence").json()
    assert gone["present"] is True and gone["watching"] != "watched"


def test_the_timeline_marks_changes_and_names_lost_events(site):  # noqa: F811
    site.running(5, "Drive")
    site.beats(5 + 1 / 12, 10)
    site.describe(6, "Drive", shapes={"Drive": WIDER})
    site.look(7)
    lose(site, 8)
    out = timeline(site.core, at(10), 24)
    assert "zone_shape" in {c["what"] for c in out["coverage"]["changes"]}
    [camera] = out["cameras"]
    [zone] = camera["zones"]
    assert zone["changed"] and set(zone["changed"]) <= set(camera["changed"])
    assert out["coverage"]["losses"] == [{"node_id": "n1", "lost": 3, "damaged": 0}]


def test_the_report_names_lost_events_for_what_began_before_they_were_reported(served):  # noqa: F811
    served.running(72, "Drive")
    lose(served, 30)
    served.at(72)

    def rows(role):
        text = served.get("/api/report", role, since="2026-12-01", until="2026-12-04", tz="UTC").text
        return list(csv.DictReader(io.StringIO(text)))
    got = {(r["period"], r["area"]): r["node_losses"] for r in rows("operator")}
    assert got["2026-12-01", "site"] == got["2026-12-02", "site"] == got["2026-12-02", "zone"] == "n1 lost 3"
    assert got["2026-12-03", "site"] == ""
    assert {r["node_losses"] for r in rows("viewer")} == {""}


def test_each_kind_of_loss_is_dated_by_itself(served):  # noqa: F811
    served.running(72, "Drive")
    lose(served, 10)
    served.put("node.status", 50, {"remote_settings": False, "commands_refused": 0, "events_lost": 3,
                                   "spool_damaged": 1, "instance": 1}, sensor="n1-supervisor", node="n1")
    served.at(72)
    text = served.get("/api/report", "operator", since="2026-12-01", until="2026-12-04", tz="UTC").text
    got = {r["period"]: r["node_losses"] for r in csv.DictReader(io.StringIO(text)) if r["area"] == "site"}
    assert got == {"2026-12-01": "n1 lost 3;n1 store damaged", "2026-12-02": "n1 store damaged",
                   "2026-12-03": "n1 store damaged"}


def test_an_alert_says_that_the_setup_changed_in_the_time_it_counts(site):  # noqa: F811
    site.running(30, "Drive")
    rules = AlertRules(site.core)
    rules.save({**RULE, "type": CAR, "cooldown": 60}, at(30), at(30), "ann")

    def banner(now, viewer=False):
        [alert] = rules.current(at(now), UTC, viewer=viewer, hidden=("presence.",))["alerts"]
        return alert.get("changes")
    site.car(30, "Drive")
    assert banner(30) is None
    site.beats(30 + 1 / 12, 32)
    site.describe(31, "Drive", shapes={"Drive": WIDER, "Porch": SQUARE})
    site.look(31.5)
    site.car(31.5, "Drive")
    assert banner(31.5) == ["zone_shape"]
    assert banner(31.5, viewer=True) is None, "changes to zones are for operators"
