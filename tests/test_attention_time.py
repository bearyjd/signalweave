"""The needs-attention list under node clocks that step: order is arrival at core, durations are core's receipt clock.
Every event here is synthetic (provenance.synthetic = true)."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_core.attention import TEXT, Attention
from signalweave_events import make_event

T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
_n = [0]


def at(s):
    return T0 + timedelta(seconds=s)


def put(core, node, sensor, kind, ts, received, meta):
    """An event the node stamped `ts` that core received at `received` (the two clocks need not agree)."""
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=ts, adapter="synthetic", synthetic=True,
                   event_id=f"tm-{_n[0]:08d}", metadata=meta, retention_category="long")
    return core.ingest(json.dumps(e.to_dict()), received)


def health(core, node, sensor, ts, received, state="ok"):
    put(core, node, sensor, "sensor.health", ts, received, {"state": state, "error": None, "consecutive_failures": 0})


def status(core, node, ts, received):
    put(core, node, f"{node}-supervisor", "node.status", ts, received, {"remote_settings": True, "commands_refused": 0})


def shown(core, now):
    out = Attention(core).report(now)
    return {(i["cause"], i["sensor"]): i for g in out["nodes"] for i in g["issues"]}, out


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def test_a_node_clock_stepping_back_does_not_hide_a_failing_sensor(core):
    status(core, "n1", at(1000), at(1000))
    health(core, "n1", "cam", at(1000), at(1000), "ok")
    for k in range(6):  # the node's clock stepped back 500 s: its stamps are older than the ok report's
        status(core, "n1", at(1000 + 60 * k - 500), at(1000 + 60 * k))
        health(core, "n1", "cam", at(1000 + 60 * k - 500), at(1000 + 60 * k), "failed")
    found, out = shown(core, at(1330))
    assert ("failed", "cam") in found and out["status"] == "attention"


def test_the_same_step_when_core_stamps_arrival_with_the_stamp(core):
    """The probe as first reported: ok at 1000, then failed at 600..840 (receipt = stamp: core's clock is back too)."""
    status(core, "n1", at(1000), at(1000))
    health(core, "n1", "cam", at(1000), at(1000), "ok")
    for s in range(600, 841, 60):
        status(core, "n1", at(s), at(s))
        health(core, "n1", "cam", at(s), at(s), "failed")
    found, out = shown(core, at(840))
    assert ("failed", "cam") in found and out["status"] == "attention"


def test_a_recovered_sensor_is_not_kept_failed_by_a_stale_stamp(core):
    status(core, "n1", at(5000), at(5000))
    for k in range(4):
        health(core, "n1", "cam", at(5000 + 30 * k), at(5000 + 30 * k), "failed")
    assert ("failed", "cam") in shown(core, at(5120))[0]
    health(core, "n1", "cam", at(2000), at(5150), "ok")  # recovered, stamped by a clock that is 50 min behind
    status(core, "n1", at(2000), at(5150))
    shown(core, at(5160))  # the item enters its hold
    status(core, "n1", at(2000 + 700), at(5160 + 700))
    health(core, "n1", "cam", at(2000 + 700), at(5160 + 700), "ok")
    found, out = shown(core, at(5160 + 701))
    assert found == {} and out["status"] == "clear"


def test_a_live_node_with_a_clock_far_behind_is_not_offline(core):
    for k in range(10):  # every report stamped 50 minutes in the past, received on time
        status(core, "n1", at(60 * k - 3000), at(60 * k))
        health(core, "n1", "cam", at(60 * k - 3000), at(60 * k), "ok")
    found, out = shown(core, at(600))
    assert found == {} and out["status"] == "clear"


def clock_node(core):
    """n1 reports fine until t=0, then its clock jumps a day ahead: core defers (and so does not store) every event."""
    status(core, "n1", at(0), at(0))
    health(core, "n1", "cam", at(0), at(0), "ok")
    health(core, "n1", "gps", at(0), at(0), "ok")
    for t in (30, 60):
        assert put(core, "n1", "cam", "sensor.health", at(t) + timedelta(days=1), at(t),
                   {"state": "ok", "error": None, "consecutive_failures": 0}) == "deferred"


@pytest.mark.parametrize("t,suppressed", [(60, 0), (1200, 2), (3000, 2)])
def test_a_node_whose_clock_is_far_ahead_stays_a_clock_problem_not_offline(core, t, suppressed):
    clock_node(core)
    found, out = shown(core, at(t))
    assert ("clock_suspect", None) in found and ("node_offline", None) not in found
    assert found[("clock_suspect", None)]["fix"] == TEXT["clock_suspect"][2]
    assert "clock" in found[("clock_suspect", None)]["fix"]
    assert out["counts"]["suppressed"] == suppressed and len(out["nodes"]) == 1
    assert [i["cause"] for i in out["nodes"][0]["issues"]] == ["clock_suspect"]


def test_the_clock_problem_gives_way_to_offline_when_the_node_goes_quiet_for_good(core):
    clock_node(core)
    shown(core, at(60))
    found, out = shown(core, at(60 + 7300))  # the last deferred event is over the clock window old
    assert ("node_offline", None) in found and found[("node_offline", None)]["fix"] == TEXT["node_offline"][2]
    assert [i["cause"] for i in out["nodes"][0]["issues"]] == ["node_offline"]  # the clock item is in its hold
    assert not shown(core, at(60 + 7300 + 601))[0].keys() - {("node_offline", None)}


def test_a_node_that_was_never_stored_but_is_deferred_is_still_listed(core):
    assert put(core, "n9", "cam", "sensor.health", at(0) + timedelta(days=2), at(0),
               {"state": "ok", "error": None, "consecutive_failures": 0}) == "deferred"
    found, out = shown(core, at(10))
    assert ("clock_suspect", None) in found and out["status"] == "attention" and out["nodes_seen"] == 1
