"""One visit is one visit, however many zones it crosses; and only a camera that can tell a kind is watching for it."""
from datetime import datetime, timedelta, timezone

import pytest
from coverage_site import Site, at
from signalweave_analytics import arrivals_by_day, build_digest, dwell_durations, hour_of_week_heatmap
from signalweave_core.alertrules import AlertRules
from test_digest import ev

UTC = timezone.utc
T = datetime(2026, 12, 1, 9, 59, tzinfo=UTC)
M = timedelta(minutes=1)


def moved(track="t1", start=T, node="n1"):
    """Zone a at `start`, on to zone b two minutes later, gone nine minutes after that."""
    def e(kind, minutes, zone):
        return ev(f"vision.vehicle.{kind}", start + minutes * M, node=node, track=track, zone=zone)
    return [e("entered", 0, "a"), e("exited", 2, "a"), e("entered", 2, "b"), e("exited", 11, "b")]


def test_the_heatmap_counts_a_visit_once_a_day_at_its_first_entry():
    grid = hour_of_week_heatmap(moved()[::-1])
    assert sum(map(sum, grid)) == sum(arrivals_by_day(moved()).values()) == 1
    assert grid[T.weekday()][9] == 1
    assert sum(map(sum, hour_of_week_heatmap(moved() + moved(node="n2")))) == 2


def test_a_visit_through_two_zones_is_one_visit_from_first_entry_to_last_exit():
    assert dwell_durations(moved()) == [660.0]
    assert dwell_durations(moved()[::-1]) == [660.0]
    assert dwell_durations(moved() + moved(node="n2")) == [660.0, 660.0]


def test_a_visit_that_is_not_over_or_began_before_the_events_has_no_duration():
    assert dwell_durations(moved()[:3]) == []  # still in zone b
    assert dwell_durations(moved()[1:]) == []  # the entry into zone a is not among them
    at_once = [ev(f"vision.vehicle.{k}", T, track="t1") for k in ("entered", "exited")]
    assert dwell_durations(at_once) == [0.0]


def test_the_digest_counts_a_visit_once_also_over_the_turn_of_the_hour():
    out = build_digest(moved(), UTC, now=T + 3 * timedelta(hours=1), site=[], sensors={}, first_day=None)
    assert out["arrivals"] == 1 and out["visits"] == 1 and out["dwell_median_s"] == 660.0
    assert "Arrivals: 1 in " in out["lines"][0]


def test_a_visit_that_began_before_the_window_is_no_arrival_in_it():
    out = build_digest(moved(), UTC, now=T + timedelta(hours=2, minutes=1), site=[], sensors={}, first_day=None,
                       hours=2)
    assert out["window"]["start"].startswith("2026-12-01T10:00")
    assert out["arrivals"] == 0 and out["visits"] == 0


def rule(kind):
    return {"kind": "activity", "type": kind, "zone": None, "days": list(range(7)), "start": 0, "end": 0,
            "source": "all", "cooldown": 30, "enabled": True}


def motion_only_site(*kinds, seen=None):
    s = Site()
    s.describe(0, "Drive", vehicles=False)
    s.health(0, started=True)
    s.beats(1 / 12, 5)
    if seen:
        s.put(seen, 0.5, {"track_id": "t1"}, zone="Drive")
    s.look(5)
    rules = AlertRules(s.core)
    for kind in kinds:
        rules.save(rule(kind), at(5), at(5), "admin")
    now = rules.current(at(5), UTC, viewer=False, hidden=())["cameras_now"]
    return now, rules.past(at(1), at(5), UTC, viewer=False, hidden=())["coverage"]


@pytest.mark.parametrize("kind", ["vision.person.entered", "vision.animal.entered", "vision.package.entered"])
def test_a_motion_only_camera_does_not_watch_for_what_it_cannot_tell(kind):
    now, past = motion_only_site(kind)
    assert now == "not_watched"
    assert past["state"] == "not_watched" and past["watched_s"] == 0
    assert [g["reason"] for g in past["gaps"]] == ["motion_only"]


def test_a_motion_only_camera_still_watches_for_motion():
    now, past = motion_only_site("vision.motion.detected")
    assert now == "watched" and past["watched_s"] == past["length_s"]


def test_a_camera_that_has_told_people_watches_for_them():
    now, past = motion_only_site("vision.person.entered", seen="vision.person.entered")
    assert now == "watched" and past["watched_s"] == past["length_s"]
