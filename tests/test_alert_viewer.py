"""What a viewer may learn from the saved alerts (ADR-0027): nothing of what a camera saw in a zone it masks now, and
nothing that only the operator-only status reports tell. And what reading the problems back costs."""
import json
import random
import sys
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService, problems
from signalweave_core.alertrules import AlertRules
from signalweave_core.problems import past_problems
from signalweave_events import make_event

UTC = timezone.utc
NOW = datetime(2026, 3, 11, 12, 0, tzinfo=UTC)
SQUARE = [0.1, 0.1, 0.9, 0.1, 0.9, 0.9]
HIDDEN = ("presence.", "sensor.zones", "sensor.adapter", "node.command", "node.status")
RULE = {"kind": "activity", "type": "vision.vehicle.entered", "zone": None, "days": [0, 1, 2, 3, 4, 5, 6],
        "start": 0, "end": 0, "source": "all", "cooldown": 30, "enabled": True}
SYSTEM = {"kind": "system", "level": "all", "cooldown": 30, "enabled": True}


@pytest.fixture
def core():
    c = CoreService()
    yield c
    c.close()


def at(**kw):
    """A time after NOW (before it, if negative)."""
    return NOW + timedelta(**kw)


def store(core, kind, when, *, arrived=None, node="pi", sensor="a-cam", zone=None, retention="standard", **metadata):
    e = make_event(event_type=kind, when=when, sensor_id=sensor, node_id=node, adapter="test", zone=zone,
                   synthetic=False, retention_category=retention, metadata=metadata)
    assert core.ingest(json.dumps(e.to_dict()), arrived or when) == "accepted"
    return e.event_id


def report(core, when, *names, **kw):
    """What the edge says of a camera at every start and once an hour: the camera, and each zone that is not masked."""
    store(core, "sensor.adapter", when, adapter="motion", synthetic=False, **kw)
    for name in names:
        store(core, "sensor.zones", when, zone=name, polygon=SQUARE, **kw)


def entered(core, when, zone="Porch", **kw):
    return store(core, "vision.vehicle.entered", when, zone=zone, track_id="t1", **kw)


def ok(core, when, **kw):
    store(core, "sensor.health", when, state="ok", **kw)


def rule(core, **changes):
    return AlertRules(core).save({**RULE, **changes}, NOW, NOW, "op")["id"]


def seen(core, now, viewer=True):
    """(rules shown, events counted now, events counted in the history)"""
    view = {"viewer": viewer, "hidden": HIDDEN if viewer else ()}
    rules = AlertRules(core)
    out, history = rules.current(now, UTC, **view), rules.past(now - timedelta(days=7), now, UTC, **view)
    assert [r["id"] for r in out["rules"]] == [r["id"] for r in history["rules"]]
    return len(out["rules"]), sum(a["count"] for a in out["alerts"]), sum(e["count"] for e in history["entries"])


# -- the cost of reading back --------------------------------------------------------------------------------------
def test_total_overlap_is_that_of_every_span_added_up():
    pick = random.Random(3)
    for _ in range(300):
        spans = [(at(seconds=a), at(seconds=a + pick.randrange(-5, 40))) for a in pick.choices(range(100), k=8)]
        a = pick.randrange(-10, 120)
        span = at(seconds=a), at(seconds=a + pick.randrange(-5, 60))
        assert problems._Spans(spans).overlap(span) == sum(
            (max(timedelta(0), min(span[1], e) - max(span[0], s)) for s, e in spans), timedelta(0))
    huge = [(problems.FIRST, problems.LAST)] * 1000
    assert problems._Spans(huge).overlap((NOW, at(seconds=1))) == timedelta(seconds=1000)


def test_the_work_grows_with_the_gaps_and_not_with_their_square():
    """Every sensor is silent in every gap of its node, and that in every gap of the server."""
    def lines(gaps):
        core, count = CoreService(), 0
        try:
            for i in range(gaps + 1):
                for sensor in ("a-cam", "b-cam"):
                    ok(core, at(hours=i), sensor=sensor)

            def trace(frame, event, _arg):
                nonlocal count
                if frame.f_code.co_filename != problems.__file__:
                    return None
                count += event == "line"
                return trace
            before = sys.gettrace()
            sys.settrace(trace)
            try:
                found = past_problems(core, NOW, at(hours=gaps), [])
            finally:
                sys.settrace(before)
            assert len(found) == gaps
            return count
        finally:
            core.close()
    assert lines(160) < 2.3 * lines(80)
