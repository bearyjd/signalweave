import json

import pytest
from signalweave_analytics.journey import Journey, enrolled_episodes
from signalweave_sim.journey import demo


def test_offline_trip():
    pair = demo()
    trip, control = pair.values()
    assert trip["review"]["reasons"] == ["phone_reported_travel", "owner_marks_in_separate_segments"]
    assert list(trip["review"]["observations"]) == ["mark-320", "mark-530", "phone-warning"]
    assert len(trip["evidence"]) == 2 and all(v["camera"] == "missing" for v in trip["evidence"].values())
    assert control["review"]["urgency"] == "routine" and not control["review"]["reasons"]
    for result in pair.values():
        assert result["backlog"] == 0 and result["overflows"] == 1 and result["equipment_episodes"] == 2
        assert result["home"] == ["2026-12-29T14:05:20Z"]
        modes = [m for _, m in result["review"]["transitions"]]
        assert modes == ["gps_available", "vehicular", "gps_gap", "gps_available", "stopped", "vehicular",
                         "stopped", "vehicular", "stopped", "home"]
    assert json.dumps(demo()) == json.dumps(pair)


def test_reporting_without_a_fix():
    j = Journey()
    j.report("a", 0, "nearby")
    j.report("b", 1, "mark")
    j.report("c", 2, "mark")
    assert not j.review()["reasons"]
    j.report("d", 3, "travel")
    j.report("d", 4, "travel")
    assert j.review()["urgency"] == "review" and len(j.reports) == 4
    j.report("e", 5, "distress")
    assert j.review()["urgency"] == "urgent"
    with pytest.raises(ValueError):
        j.report("f", 6, "invalid")


def test_fix_age_and_dwell():
    j = Journey()
    values = dict(speed=1, accuracy=10, displacement=21)
    for at in (0, 15, 30):
        j.fix(at, **values)
    assert j.mode == "pedestrian"
    j.fix(44, age=14, **values)
    j.report("a", 46, "mark")
    assert j.reports["a"]["segment"] is None
    j.fix(45, age=16, **values)
    assert not j.covered and j.started
    j.fix(42, **values)
    assert not j.covered
    for at in range(60, 661, 10):
        j.fix(at, speed=0, accuracy=30, displacement=0)
    assert j.mode == "parked" and not j.ended


@pytest.mark.parametrize("speed,accuracy,distance", [(0.8, 5, 50), (6, 31, 80), (6, 5, 10), (101, 2, 80)])
def test_no_departure(speed, accuracy, distance):
    j = Journey()
    for at in range(80):
        j.fix(at, speed=speed, accuracy=accuracy, displacement=distance)
    assert not j.started


def test_reenrollment():
    def presence(t, withdrawn=False):
        return {"event_type": "presence.enrolled_device", "node_id": "n", "provenance": {"synthetic": True},
                "timestamp": f"2026-12-29T12:00:0{t}Z",
                "metadata": {"present": not withdrawn, "enrollment_ref": "kit", "withdrawn": withdrawn}}
    history = [presence(1), presence(2, True), presence(2)]
    assert not enrolled_episodes(history)
    assert enrolled_episodes(history + [presence(2.5)]) == {(True, "n", "kit"): 1}
    assert enrolled_episodes(history + [presence(3)]) == {(True, "n", "kit"): 1}


def test_fix_boundaries():
    j = Journey()
    assert j.segment == 0 and j.initial_error == 0
    j.fix(15, speed=100, accuracy=30, displacement=0, age=15)
    assert j.last == 0 and j.covered
    j.fix(15, speed=1, accuracy=1, displacement=10)
    assert j.last == 0
    j.fix(16, speed=6, accuracy=2, displacement=100)
    assert j.transitions == [(0, "gps_available"), (15, "gps_gap"), (16, "gps_available")]
    j.fix(17, speed=-1, accuracy=0, displacement=0)
    assert not j.covered and j.transitions[-1] == (17, "gps_gap")
    j.fix(18, speed=6, accuracy=2, displacement=0, age=2)
    assert not j.covered


def test_movement_thresholds_and_stops():
    j = Journey()

    def fix(at, speed):
        j.fix(at, speed=speed, accuracy=1, displacement=at)

    for at, speed in [(0, 1), (10, 6), (20, 6), (30, 6)]:
        fix(at, speed)
    assert j.mode == "vehicular" and j.segment == 1
    fix(31, 6)
    assert j.segment == 1
    j.report("limit", 46, "mark")
    assert j.reports["limit"]["segment"] == 1
    for at in range(40, 141, 10):
        fix(at, 0.5)
    assert j.mode == "vehicular" and j.stopped is None
    for at in range(150, 241, 10):
        fix(at, 0)
    assert j.mode == "stopped" and j.segment == 2
    j.report("help", 240, "distress")
    assert j.review()["reasons"] == ["explicit_distress"]
    for at, speed in [(250, 1), (260, 1), (270, 6), (280, 6), (290, 6)]:
        fix(at, speed)
        if at == 280:
            assert j.mode == "moving" and j.segment == 3
    assert j.mode == "vehicular" and j.segment == 3


def test_default_fix_age():
    j = Journey()
    j.fix(0, speed=0, accuracy=1, displacement=0)
    assert j.last == 0 and j.stopped is None


def test_manual_controls_survive_pause_and_restart():
    from dataclasses import asdict

    j = Journey()
    assert j.control(0, "pause") is False
    assert j.control(0, "resume") is False
    assert j.control(0, "end") is False
    assert j.control(float("nan"), "start") is False
    assert j.control(0, "start") and j.started and j.segment == 1
    assert j.control(1, "start") is False
    j.fix(10, speed=8, accuracy=5, displacement=30)
    assert j.control(9, "pause") is False
    assert j.control(10, "pause") and j.paused and not j.covered
    assert j.control(11, "pause") is False
    assert j.moving is j.last is j.fast is j.stopped is None
    j = Journey(**json.loads(json.dumps(asdict(j))))
    j.fix(20, speed=8, accuracy=5, displacement=80)
    assert not j.covered and j.received == j.control_at == 10
    j.report("button", 20, "mark")
    assert j.reports["button"]["segment"] is None
    assert j.control(30, "resume") and not j.paused
    assert j.control(31, "resume") is False
    j.fix(33, speed=8, accuracy=5, displacement=50, age=4)
    assert not j.covered
    j.fix(34, speed=8, accuracy=5, displacement=60, age=4)
    assert j.covered and j.moving == 30
    assert j.control(40, "pause")
    assert j.control(41, "end") and j.ended and not j.paused
    assert j.control(42, "pause") is False
    assert j.transitions[-1] == (41, "end")
    assert j.control(43, "start") is False


@pytest.mark.parametrize("automatic", [True, False])
def test_new_marks_stay_outside_closed_trip(automatic):
    j = Journey()
    j.control(0, "start")
    j.fix(1, speed=1, accuracy=1, displacement=0)
    j.report("first", 1, "mark")
    for at in range(10, 611, 10):
        j.fix(at, speed=0, accuracy=1, displacement=0, home=automatic)
    if not automatic:
        assert j.covered and j.control(611, "end")
    assert j.ended and not j.covered
    j.report("first", 612, "mark")
    j.report("late", 613, "mark")
    j.report("late", 614, "mark")
    assert j.unassigned == {"late": {"at": 613, "kind": "mark", "segment": None}}
    assert list(j.reports) == ["first"] and not j.review()["reasons"]
