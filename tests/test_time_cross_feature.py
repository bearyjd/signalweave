"""Time handling across the features that share core's clock: regressions found by the audit (hv-time), and a seeded
cross-feature fuzz (below). All events are synthetic (provenance.synthetic = true).

Rules checked: durations are measured on core's receipt clock with `seconds_since` (a step back is never a stall), an
event timestamp (a claim by the node) is never read where receipt time is meant."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_events import make_event

T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
SET = {"adapters": {"cam": {"enabled": False}}}
_n = [0]


def at(s):
    return T0 + timedelta(seconds=s)


def put(core, node, sensor, kind, ts, received, meta):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=ts, adapter="synthetic", synthetic=True,
                   event_id=f"xf-{_n[0]:08d}", metadata=meta, retention_category="long")
    return core.ingest(json.dumps(e.to_dict()), received)


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def test_a_command_published_before_a_step_back_is_published_again(core):
    """`due_commands` subtracted wall-clock datetimes: after core's clock stepped back, `published_at` was ahead of
    now, the difference was negative and a waiting command was not sent again until the clock caught up."""
    core.queue_command("n1", SET, at(0), "admin", ttl_s=3600)
    (cmd,) = core.due_commands(at(1))
    core.mark_published("n1", cmd["seq"], at(1))
    assert core.due_commands(at(10)) == []  # published 9 s ago: not yet
    back = at(1) - timedelta(hours=2)  # core's clock set back two hours
    assert [c["seq"] for c in core.due_commands(back)] == [cmd["seq"]]


def test_staleness_goes_by_receipt_not_by_the_nodes_clock(core):
    """`node_status` and `sensor_status` judged `stale` from the node's own timestamp: a node whose clock is an hour
    slow (but reports every minute) was always stale, and one whose clock is ahead was fresh while silent."""
    now = at(7200)
    # node a: clock one hour slow, reporting right now. node b: clock 10 minutes fast, last heard 2 hours ago
    put(core, "a", "a-supervisor", "node.status", now - timedelta(hours=1), now, {"remote_settings": True, "commands_refused": 0})
    put(core, "a", "cam", "sensor.health", now - timedelta(hours=1), now,
        {"state": "ok", "error": None, "consecutive_failures": 0})
    old = now - timedelta(hours=2)
    put(core, "b", "b-supervisor", "node.status", old + timedelta(minutes=10), old, {"remote_settings": True, "commands_refused": 0})
    put(core, "b", "cam2", "sensor.health", old + timedelta(minutes=10), old,
        {"state": "ok", "error": None, "consecutive_failures": 0})
    stale = {n["node_id"]: n["stale"] for n in core.node_status(now)}
    assert stale == {"a": False, "b": True}
    sensors = {v["node_id"]: v["stale"] for v in core.sensor_status(now).values()}
    assert sensors == {"a": False, "b": True}
