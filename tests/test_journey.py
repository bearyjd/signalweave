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
    assert enrolled_episodes(history + [presence(3)]) == {(True, "n", "kit"): 1}
