"""Maintenance (W4): a node or sensor taken offline on purpose. Not ignore: it holds back what the target raises while
it lasts, never clears or hides anything for good, and ends by itself. Every event here is synthetic."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_core.attention import MAINTENANCE_MINUTES, NOT_MAINTAINABLE, TEXT, Attention
from signalweave_events import format_ts, make_event

T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
_n = [0]


def at(s):
    return T0 + timedelta(seconds=s)


def put(core, node, sensor, kind, when, meta):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=when, adapter="synthetic", synthetic=True,
                   event_id=f"mt-{_n[0]:08d}", metadata=meta)
    assert core.ingest(json.dumps(e.to_dict()), when) == "accepted"


def health(core, node, sensor, s, state="ok", error=None):
    put(core, node, sensor, "sensor.health", at(s), {"state": state, "error": error, "consecutive_failures": 0})


def status(core, node, s):
    put(core, node, f"{node}-supervisor", "node.status", at(s), {"remote_settings": True, "commands_refused": 0})


def report(att, s):
    att.note_alive(at(s - 30))
    return att.report(at(s))


def causes(out):
    return {(i["node"], i["sensor"], i["cause"]) for g in out["nodes"] for i in g["issues"]}


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def world(core):
    for n in ("n1", "n2"):
        status(core, n, 0)
        health(core, n, "cam", 0)
    health(core, "n1", "gps", 0)


def test_bounds_are_documented_and_enforced(core):
    world(core)
    a = Attention(core)
    low, high, default = MAINTENANCE_MINUTES
    assert low <= default <= high and high == 1440
    for bad in (low - 1, high + 1, 0, -5, True, 1.5, "60"):
        with pytest.raises(ValueError):
            a.maintain("n1", "", bad, at(10), "admin")
    with pytest.raises(KeyError):
        a.maintain("nope", "", 60, at(10), "admin")
    with pytest.raises(KeyError):
        a.maintain("n1", "nope", 60, at(10), "admin")
    with pytest.raises(KeyError):
        a.maintain("", "", 60, at(10), "admin")
    a.maintain("n1", "", low, at(10), "admin")
    a.maintain("n1", "gps", high, at(10), "admin")


def test_a_node_in_maintenance_is_a_row_not_a_problem_and_comes_back_when_it_ends(core):
    world(core)
    a = Attention(core)
    until = a.maintain("n1", "", 60, at(100), "admin")
    assert until == at(100 + 3600)
    # n1 goes quiet and its sensor fails while it is being moved
    health(core, "n2", "cam", 1000)
    status(core, "n2", 1000)
    out = report(a, 1500)
    assert causes(out) == set() and out["status"] == "clear" and out["counts"]["maintenance"] == 1
    m = out["maintenance"][0]
    assert (m["node"], m["sensor"], m["by"], m["until"]) == ("n1", None, "admin", format_ts(until))
    assert m["text"] == "In maintenance until 2026-03-02T13:01Z."
    assert m["held"] == 3  # its silence, and the two sensors that stand under it
    # silent for a long time, still in maintenance: its offline item is held back, counted
    status(core, "n2", 2400)
    health(core, "n2", "cam", 2400)
    out = report(a, 2400)
    assert causes(out) == set() and out["maintenance"][0]["held"] >= 1
    # the time ends (at 3700) and n1 is still silent: it is raised at once, with the time it really began
    status(core, "n2", 3800)
    health(core, "n2", "cam", 3800)
    out = report(a, 3800)
    assert causes(out) == {("n1", None, "node_offline")} and out["status"] == "attention"
    assert out["maintenance"] == [] and out["counts"]["maintenance"] == 0
    assert out["nodes"][0]["issues"][0]["first_seen"] == format_ts(at(900))
    assert a.maintenance(at(3800)) == []
    assert core.db.execute("SELECT COUNT(*) FROM attention_maintenance").fetchone()[0] == 0  # forgotten


def test_a_sensor_in_maintenance_holds_only_that_sensor(core):
    world(core)
    a = Attention(core)
    a.maintain("n1", "gps", 120, at(10), "admin")
    health(core, "n1", "gps", 20, "failed", "PermissionError")
    health(core, "n1", "cam", 20, "failed", "RuntimeError")
    status(core, "n1", 20)
    out = report(a, 200)
    assert causes(out) == {("n1", "cam", "adapter_error")}  # the camera is not in maintenance
    m = out["maintenance"][0]
    assert (m["node"], m["sensor"], m["held"]) == ("n1", "gps", 1)
    health(core, "n1", "gps", 300)  # fixed while in maintenance: it clears as without maintenance
    for s in (400, 800, 1200, 1300):
        status(core, "n1", s)
        health(core, "n1", "cam", s, "failed", "RuntimeError")
        health(core, "n1", "gps", s)
        report(a, s)
    assert core.db.execute("SELECT COUNT(*) FROM attention_issues WHERE sensor_id='gps'").fetchone()[0] == 0


def test_a_sensor_still_failing_after_the_end_is_raised_as_usual(core):
    status(core, "n1", 0)
    health(core, "n1", "cam", 0)
    a = Attention(core)
    a.maintain("n1", "cam", 15, at(10), "admin")  # until 910
    health(core, "n1", "cam", 20, "failed")
    status(core, "n1", 20)
    status(core, "n1", 800)
    assert causes(report(a, 800)) == set()
    status(core, "n1", 1000)
    out = report(a, 1000)
    assert causes(out) == {("n1", "cam", "failed")} and out["status"] == "attention"
    assert out["nodes"][0]["issues"][0]["first_seen"] == format_ts(at(20))


def test_ended_early_by_an_admin_and_audited(core):
    world(core)
    a = Attention(core)
    a.maintain("n1", "", 60, at(10), "alice", at(11))
    assert a.end_maintenance("n1", "", at(50), "bob") is True
    assert a.end_maintenance("n1", "", at(51), "bob") is False
    kinds = [(k, d) for _, k, d in core.audit_log() if k.startswith("attention.maintenance")]
    assert [k for k, _ in kinds] == ["attention.maintenance_started", "attention.maintenance_ended"]
    assert kinds[0][1] == {"by": "alice", "node": "n1", "sensor": None, "minutes": 60}
    assert kinds[1][1] == {"by": "bob", "node": "n1", "sensor": None}


def test_never_hides_a_clock_a_second_install_or_a_server_wide_item(core):
    assert {"node_conflict", "clock_suspect", "server_clock", "ingest_silent"} == NOT_MAINTAINABLE
    assert NOT_MAINTAINABLE <= set(TEXT)
    # three nodes go quiet together while two of them are in maintenance: only the third counts, so there is no
    # server item made of the two; and when all three are silent and none is in maintenance there is one
    for n in ("a", "b", "c"):
        status(core, n, 0)
        health(core, n, "cam", 0)
    a = Attention(core)
    a.maintain("a", "", 600, at(10), "admin")
    a.maintain("b", "", 600, at(10), "admin")
    out = report(a, 1500)
    assert causes(out) == {("c", None, "node_offline")} and out["counts"]["maintenance"] == 2
    b = Attention(CoreService(profile="production"))
    for n in ("a", "b", "c"):
        status(b.core, n, 0)
        health(b.core, n, "cam", 0)
    assert (None, None, "ingest_silent") in causes(report(b, 1500))
    b.core.close()
    # a node's own wrong clock is never held back by maintenance
    health(core, "c", "cam", 1600)  # sets it alive again
    a.maintain("c", "", 600, at(1600), "admin")
    put(core, "c", "cam", "sensor.health", at(1700), {"state": "ok", "error": None, "consecutive_failures": 0})
    e = make_event(sensor_id="cam", node_id="c", event_type="sensor.health", when=at(1700) + timedelta(hours=6),
                   adapter="synthetic", synthetic=True, event_id="mt-future", metadata={"state": "ok"})
    core.ingest(json.dumps(e.to_dict()), at(1710))
    out = report(a, 1720)
    assert ("c", None, "clock_suspect") in causes(out)


def test_checking_does_not_wait_for_a_node_in_maintenance(core):
    world(core)
    a = Attention(core)
    a.maintain("n1", "", 600, at(10), "admin")
    a.note_alive(at(20))
    out = a.report(at(2000))  # core was away
    assert out["checking"] is not None and out["checking"]["nodes"] == 1  # n2 only
    status(core, "n2", 2010)
    health(core, "n2", "cam", 2010)
    out = report(a, 2040)
    assert out["checking"] is None


def test_a_step_back_of_the_clock_keeps_the_time_left(core):
    world(core)
    a = Attention(core)
    a.maintain("n1", "", 60, at(100), "admin")  # until 3700
    report(a, 200)
    out = a.report(at(200 - 3000))  # core's clock is put back 50 minutes
    assert out["maintenance"][0]["until"] == format_ts(at(700))  # moved with it: 3500 s left stay 3500 s left


def test_a_forward_jump_ends_it_when_its_time_is_up(core):
    world(core)
    a = Attention(core)
    a.maintain("n1", "", 60, at(100), "admin")
    report(a, 200)
    out = a.report(at(200 + 86400))  # core was away: it says so, and the maintenance is over
    assert out["maintenance"] == [] and out["checking"] is not None
    status(core, "n2", 200 + 86400 + 1000)
    health(core, "n2", "cam", 200 + 86400 + 1000)
    out = report(a, 200 + 86400 + 1000)
    assert ("n1", None, "node_offline") in causes(out)


def test_a_time_far_in_the_future_is_not_a_maintenance(core):
    world(core)
    a = Attention(core)
    with core.db:
        core.db.execute("INSERT INTO attention_maintenance VALUES ('n1','','admin',?,?)",
                        (format_ts(at(0)), format_ts(at(0) + timedelta(days=30))))
    assert a.maintenance(at(100)) == []
