"""What `coverage()` tells a viewer: the same bytes whatever zones a camera masks, had, or saw something in, and nothing
of receipts, losses, zones or forgotten nodes (ADR-0029, decision 7). Everything here is made up."""
import json
import re

import pytest
from coverage_site import T0, VEHICLES, WIDER, H, Site, told
from signalweave_core import cameras, privacy_surface
from signalweave_core.alertrules import AlertRules
from signalweave_core.attention import Attention

DAY = 24
SEEN = {"failed", "off", "restarted", "silent", "not_heard", "expired", "motion_only", "no_camera", "not_shown",
        "other"}


def shown(site, now):
    return tuple(sorted(AlertRules(site.core).zones_shown(T0 + now * H)))


def answer(site, since, until, now=None, zones=None, **kw):
    now = until if now is None else now
    got = site.ask(since, until, now, viewer_zones=shown(site, now) if zones is None else zones, **kw)
    assert got.zones is None and got.changes_from is None and got.losses == []
    out = got.as_json()
    assert {g["reason"] for g in out["gaps"]} <= SEEN
    assert {c["what"] for c in out["changes"]} <= {"first_report", "removed", "returned"}
    return out


def store(plan, *, until=72, cars=(), upgraded=0):
    """A camera with an outage, that has the zones of `plan` from each hour on, with what it saw in them. `upgraded`:
    when it began to describe itself, and core to keep the list."""
    site = Site()
    site.beats(0, 30, started=True)
    site.beats(33, until)
    for hour in range(until):
        zones = plan[max(h for h in plan if h <= hour)]
        if hour >= upgraded and not 30 < hour < 33:
            site.describe(hour, *zones)
        for h, zone in cars:
            if h == hour:
                site.car(h + 0.5, zone)
        if hour >= upgraded and hour % 8 == 0:
            site.look(hour + 0.5)
    site.look(until)
    return site


ONE, BOTH = ("Drive",), ("Drive", "Porch")


@pytest.mark.parametrize("a,b,differ", [
    ({"plan": {0: BOTH, 10: ONE}}, {"plan": {0: ONE}}, True),  # masked or removed since, or never there
    ({"plan": {0: BOTH, 10: ONE, 34: BOTH}}, {"plan": {0: BOTH}}, True),  # masked for a day, or not
    ({"plan": {0: BOTH, 10: ()}}, {"plan": {0: ()}}, True),  # every zone masked, or a camera without zones
    ({"plan": {0: BOTH, 10: ONE}, "cars": [(5, "Porch"), (8, "Porch")]}, {"plan": {0: BOTH, 10: ONE}}, False),
    # before the first description the events tell since when it could count: not those of a zone that is masked
    ({"plan": {0: ONE}, "cars": [(5, "Porch"), (40, "Drive")], "upgraded": 56},
     {"plan": {0: ONE}, "cars": [(40, "Drive")], "upgraded": 56}, True),
], ids=["masked", "masked for a day", "all masked", "events", "events before the first description"])
def test_a_viewer_gets_the_same_bytes(a, b, differ):
    sites = [store(**a), store(**b)]
    assert shown(sites[0], 72) == shown(sites[1], 72)
    for since, until in ((0, 72), (6, 40), (71, 72)):
        for zone in (None, "Drive", "Porch"):
            for types in (VEHICLES, ("vision.",)):
                one, two = (json.dumps(answer(s, since, until, 72, zone=zone, types=types)) for s in sites)
                assert one == two, (since, until, zone, types)
    operator = [json.dumps([s.ask(0, 72, zone=zone).as_json() for zone in (None, "Porch")]) for s in sites]
    assert (operator[0] != operator[1]) is differ, "the stores are not the same to an operator"
    for s in sites:
        s.core.close()


def test_the_days_before_the_first_description_are_told_from_the_events_a_viewer_may_know():
    site = Site()
    site.beats(0, 12 * DAY)
    site.car(DAY + 1, "Porch")
    site.car(3 * DAY + 1, "Drive")
    site.car(4 * DAY + 1)
    site.describe(10 * DAY, "Drive")
    site.look(12 * DAY)
    zones = (("n1", "porch", "Drive"),)
    assert site.told(0, 12 * DAY) == [(0, DAY, "not_recorded"), (DAY, 12 * DAY, "watched")]
    assert site.told(0, 12 * DAY, viewer_zones=zones) == [(0, 3 * DAY, "other"), (3 * DAY, 12 * DAY, "watched")]
    assert site.told(0, 12 * DAY, viewer_zones=())[0] == (0, 4 * DAY, "other")
    site.core.close()


def test_the_coverage_of_a_zone_is_that_of_the_cameras_that_show_it_now():
    site = store({0: BOTH, 10: ONE})
    assert told(site.ask(0, 72, zone="Drive", viewer_zones=(("n1", "porch", "Drive"),)).site) == [
        (0, 30, "watched"), (30, 33, "silent"), (33, 72, "watched")]
    for zone in ("Porch", "Nowhere"):
        assert site.told(0, 72, zone=zone, viewer_zones=(("n1", "porch", "Drive"),)) == [(0, 72, "no_camera")]
    site.core.close()


def test_a_camera_silent_for_over_a_week_is_not_shown():
    site = store({0: ONE})
    assert site.told(0, 9 * DAY, viewer_zones=shown(site, 9 * DAY))[-1][2] == "not_heard"
    late = 72 + 7 * DAY + 1
    assert site.told(0, late, viewer_zones=shown(site, late)) == [(0, late, "not_shown")]
    assert not site.ask(0, late, viewer_zones=()).may_change and site.ask(0, late).may_change
    assert site.ask(0, late).times.watched == 69 * H, "an operator still sees what it did"
    site.core.set_retention({"short": 2}, T0 + 72 * H, "ann")
    assert site.told(0, 72 + 49, viewer_zones=())[0][2] == "not_shown"
    site.core.close()


def test_nothing_of_receipts_losses_zones_or_a_forgotten_node_is_told():
    site = store({0: BOTH})
    site.describe(71.5, *BOTH, shapes={"Porch": WIDER}, version="1.2")
    site.beats(0, 20, sensor="gone", node="n2")
    site.describe(0, "Yard", sensor="gone", node="n2")
    site.put("node.status", 71, {"remote_settings": False, "commands_refused": 0, "events_lost": 40, "instance": 5},
             sensor="n1-supervisor")
    site.look(72)
    Attention(site.core).forget("n2", T0 + 72 * H, "ann")
    text = json.dumps({k: v for k, v in answer(site, 0, 72).items() if k != "rule"})
    assert "n2" not in text and "gone" not in text and "Porch" not in text and "Yard" not in text
    assert '"40"' not in text and ": 40" not in text
    assert not re.search(r":02(\.\d+)?Z", text), "every receipt in this store is two seconds past"
    assert "n2" in json.dumps(site.ask(0, 72).as_json()) and "Porch" in json.dumps(site.ask(0, 72).as_json())
    site.core.close()


def test_a_node_that_came_back_does_not_tell_when_its_first_message_came():
    """It may have been an event in a zone that the viewer is not shown."""
    def site_with(first):
        site = store({0: ONE}, until=24)
        Attention(site.core).forget("n1", T0 + 30 * H, "ann")
        site.car(first, "Porch")
        site.beats(40, 60)
        site.describe(40, *ONE)
        site.look(60)
        return site

    one, two = site_with(35.1234), site_with(38.4321)
    assert answer(one, 0, 60) == answer(two, 0, 60)
    assert [c["at"] for c in answer(one, 0, 60)["changes"]] == ["2026-12-01T00:00:00Z"]
    assert one.told(20, 60, viewer_zones=shown(one, 60)) == [
        (20, 30, "watched"), (30, 40, "silent"), (40, 60, "watched")]
    assert one.ask(0, 60).as_json() != two.ask(0, 60).as_json(), "an operator is told"
    for s in (one, two):
        s.core.close()


def test_no_time_of_receipt_is_told_to_the_minute():
    site = Site()
    site.beats(0, 5, came=7.123)  # all held back
    site.look(7.2)
    assert [c["at"] for c in answer(site, 0, 8)["changes"]] == ["2026-12-01T07:00:00Z"]
    site.core.close()
    site = store({0: ONE})
    assert answer(site, -24, 72)["known_from"] is None
    site.core.set_retention({"standard": 2}, T0 + 71 * H, "ann")  # the limit may be the time of a record
    assert answer(site, -24, 72.3)["known_from"] == "2026-12-02T01:00:00Z"
    assert site.ask(-24, 72.3).as_json()["known_from"] == "2026-12-02T00:18:00Z"
    site.core.close()


def test_the_reasons_that_are_for_operators_are_one_to_a_viewer():
    site = store({0: BOTH})
    site.put("audit.privacy_drop", 50, {"reason": "invalid_label", "dropped_event_id": "ab" * 16,
                                        "dropped_event_type": "vision.vehicle.entered"})
    for hour in (5, 7, 35):
        site.car(hour)
    site.core.delete_events(T0 + 72 * H, "ann", since="2026-12-01T04:00:00Z", until="2026-12-01T06:00:00Z",
                            prefix="vision.")
    assert {why for *_, why in site.told(0, 72)} == {"watched", "deleted", "silent", "refused"}
    assert {g["reason"] for g in answer(site, 0, 72)["gaps"]} == {"other", "silent"}
    site.core.close()


def test_the_removal_of_a_camera_does_not_tell_when_its_last_report_came():
    for fast, told_at in ((33, "2026-12-01T05:00:33Z"), (1800, "2026-12-01T06:00:00Z")):  # seconds
        site = Site()
        site.beats(0, 5, off=fast / 3600)
        site.look(5)
        cameras.remove(site.core, "n1", "porch", None, T0 + 30 * H, "ann")
        removed = [c["at"] for c in answer(site, 0, 30)["changes"] if c["what"] == "removed"]
        assert removed == [told_at], "the last report came at 05:00:02"
        site.look(30)
        assert cameras.load(site.core)["cameras"][0]["expected"][-1][1] == told_at, "it is not back"
        site.core.close()


@pytest.mark.parametrize("sensor", ["porch", "front-cam"])
def test_an_event_of_a_hidden_zone_does_not_tell_that_a_sensor_is_a_camera(sensor):
    """Without a description, an operator knows it by its events."""
    def site_with(*events):
        site = Site()
        site.beats(0, 5, sensor=sensor)
        site.health(5.01, "failed", sensor=sensor)
        for zone in events:
            site.car(2, zone, sensor=sensor)
        site.look(9)
        return site

    none, hidden, seen = site_with(), site_with("Porch"), site_with(None)
    assert answer(hidden, 0, 9, zones=()) == answer(none, 0, 9, zones=())
    assert (hidden.ask(0, 9).as_json() != none.ask(0, 9).as_json())
    assert answer(seen, 0, 9, zones=())["gaps"][0]["reason"] == "failed", "this one the viewer may know"
    for s in (none, hidden, seen):
        s.core.close()


def test_a_list_that_is_full_or_missing_is_no_more_than_uncertain_to_a_viewer():
    site = Site()
    assert site.told(0, 5, viewer_zones=()) == [(0, 5, "other")] != site.told(0, 5)
    site.core.close()


def test_a_zone_that_was_forgotten_is_told_only_if_the_viewer_is_shown_it():
    site = store({0: BOTH, 10: ONE}, cars=[(5, "Porch"), (7, "Drive")])
    before = answer(site, 0, 72)
    privacy_surface.forget(site.core, T0 + 72 * H, "ann", expect=1, zone="Porch")
    assert answer(site, 0, 72) == before
    assert site.told(0, 72) == [(0, 72, "deleted")]
    privacy_surface.forget(site.core, T0 + 72 * H, "ann", expect=1, zone="Drive")
    assert {g["reason"] for g in answer(site, 0, 72)["gaps"]} == {"other"}
    site.core.close()


@pytest.mark.parametrize("forget", [True, False])
def test_a_deletion_does_not_tell_whether_there_was_an_event_in_a_hidden_zone(forget):
    def site_with(cars):
        site = store({0: BOTH, 10: ONE}, cars=cars)
        since, until = "2026-12-01T04:00:00Z", "2026-12-01T06:00:00Z"
        if forget:
            privacy_surface.forget(site.core, T0 + 72 * H, "ann", expect=len(cars), since=since, until=until)
        else:
            site.core.delete_events(T0 + 72 * H, "ann", since=since, until=until, prefix="vision.")
        return site

    one, two = site_with([(5, "Porch")]), site_with([])
    assert answer(one, 0, 72) == answer(two, 0, 72)
    assert one.told(0, 72) != two.told(0, 72), "an operator is told"
    for s in (one, two):
        s.core.close()


def test_an_event_that_was_not_refused_changes_no_state():
    site = store({0: BOTH, 10: ONE})
    before = json.dumps(answer(site, 0, 72))
    for hour, zone in ((9, "Porch"), (12, "Drive"), (20, None), (31.5, "Porch"), (71, "Drive")):
        site.car(hour, zone)
        site.put("vision.motion.detected", hour, {"area_fraction": 0.1}, zone=zone)
    site.look(72)
    assert json.dumps(answer(site, 0, 72)) == before
    site.core.close()


def test_a_simulator_under_the_name_of_a_dead_camera_does_not_hide_it_from_a_viewer():
    site = Site()
    site.running(20, sensor="a-cam")
    site.beats(0, 9, sensor="b-cam")
    site.health(9.05, "failed", sensor="b-cam")  # it never said what it is
    site.look(20)
    site.describe(19, sensor="b-cam", vision=False, vehicles=False, synthetic=True)
    site.look(20)
    for zones in ((), None):
        got = site.told(0, 20, synthetic=False, **({} if zones is None else {"viewer_zones": zones}))
        assert got[-1][2] == "failed" and got[-1][1] == 20
