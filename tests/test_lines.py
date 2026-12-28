"""Lines from end to end (ADR-0038): settings, node, camera, simulator, core and API. Made-up detections only."""
import json
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from coverage_site import T0, H, Site, at, stamp, told
from signalweave_adapter_vision import SimVision
from signalweave_adapter_vision.camera import CameraAdapter
from signalweave_adapter_vision.detector import Detection
from signalweave_analytics import arrivals_by_day, crossings_by_day, visits_by_day, zone_counts
from signalweave_core import CoreService, cameras
from signalweave_core.alertrules import ACTIVITY_TYPES, AlertRules, check
from signalweave_core.arrivals import arrivals, coverage_json, lines_json, periods, totals
from signalweave_core.cameras import line_hash
from signalweave_core.coverage import COUNTED, EVERYTHING, counts
from signalweave_core.privacy_surface import recorded_filters
from signalweave_core.service import Places
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool
from signalweave_edge.remote import RemoteControl, RemoteState
from signalweave_events.commands import LINES_RULE, SAME_NAME, validate_settings
from signalweave_events.privacy import EVENT_TYPES, REQUIRED, violation
from test_remote_settings import KEY, SQUARE, wire

UTC = timezone.utc
GATE = {"name": "Gate", "points": [[0.1, 0.6], [0.9, 0.6]]}
TURNED = {"name": "Gate", "points": [[0.9, 0.6], [0.1, 0.6]]}
YARD = {"name": "Yard", "polygon": SQUARE}
CROSSINGS = [f"vision.{k}.crossed_{w}" for k in ("person", "vehicle", "animal") for w in ("in", "out")]


# -- settings and events -----------------------------------------------------------------------------------------------
def test_lines_are_pushed_alone_with_zones_or_as_an_empty_list():
    for settings in ({"lines": {"cam": [GATE]}}, {"lines": {"cam": []}},
                     {"lines": {"cam": [GATE]}, "zones": {"cam": [YARD]}},
                     {"lines": {"cam": [GATE]}, "zones": {"other": [{**YARD, "name": "Gate"}]}},
                     {"lines": {"cam": [GATE]}, "zones_for": {"cam": "night"}},
                     {"lines": {f"c{n}": [GATE] for n in range(8)}}):
        assert validate_settings(settings) is None
    for settings, why in (({"lines": {}}, "non-empty"), ({"lines": []}, "non-empty"),
                          ({"lines": {"cam": {}}}, LINES_RULE), ({"lines": {"cam": [GATE, TURNED]}}, LINES_RULE),
                          ({"lines": {"x y!": [GATE]}}, "bad sensor id"),
                          ({"lines": {5: [GATE]}}, "bad sensor id"),
                          ({"lines": {"cam": [GATE]}, "zones": {"cam": [{**YARD, "name": "Gate"}]}}, SAME_NAME),
                          ({"lines": {"cam": [GATE]}, "options": {"cam": "x"}}, "choose an option alone"),
                          ({"lines": {"cam": [GATE]}, "zones_for": {"other": "x"}}, "zones or lines are sent for"),
                          ({"lines": {f"c{n}": [GATE] for n in range(9)}}, "too many")):
        assert why in validate_settings(settings)


def event(kind, metadata, zone=None):
    return {"event_id": "e" * 32, "sensor_id": "cam", "node_id": "n", "event_type": kind, "zone": zone,
            "metadata": metadata, "provenance": {"adapter": "a", "adapter_version": "1", "chain": []}, "quality": {}}


def test_a_passage_says_which_line_and_which_way_and_nothing_more():
    assert [t for t in EVENT_TYPES if ".crossed_" in t] == CROSSINGS
    for kind in CROSSINGS:
        assert violation(event(kind, {}, "Gate")) is None and kind not in REQUIRED
        assert violation(event(kind, {})) == violation(event(kind, {}, "")) == "unregistered_metadata"  # at which line?
        for extra in ({"track_id": "t12345678"}, {"direction": "left"}, {"dwell_s": 1}, {"color": "red"}):
            assert violation(event(kind, extra, "Gate")) == "unregistered_metadata"
    assert REQUIRED["vision.vehicle.entered"] == REQUIRED["vision.person.detected"] == ("track_id",)
    assert "vision.motion.detected" not in REQUIRED


def test_the_report_of_a_line_has_a_name_and_two_points_or_only_says_how_many():
    points = [0.1, 0.6, 0.9, 0.6]
    for meta, zone in (({"points": points}, "Gate"), ({"count": 0}, None), ({"count": 4}, None), ({"zones": 0}, None),
                       ({"zones": 12}, None)):
        assert violation(event("sensor.lines", meta, zone)) is None
    for meta, zone in (({"points": points}, None), ({"points": points[:3]}, "Gate"), ({"points": [*points, 1]}, "Gate"),
                       ({"points": None}, "Gate"), ({"count": 1}, "Gate"), ({"count": 5}, None), ({"count": -1}, None),
                       ({"count": True}, None), ({"count": 1.0}, None), ({}, None), ({}, "Gate"),
                       ({"count": 1, "points": points}, "Gate"), ({"count": 1, "points": points}, None),
                       ({"points": ["a", 1, 1, 1]}, "Gate"), ({"zones": -1}, None), ({"zones": 1.0}, None),
                       ({"zones": True}, None), ({"zones": 1001}, None), ({"zones": 1}, "Gate"),
                       ({"count": 1, "zones": 1}, None)):
        assert violation(event("sensor.lines", meta, zone)) == "unregistered_metadata", (meta, zone)


# -- a camera with made-up detections on a node ------------------------------------------------------------------------
class Boxes:
    """Stands in for the detector: the test sets what the next picture shows."""

    def __init__(self):
        self.found = []

    def detect(self, frame):
        return self.found


class Rig:
    def __init__(self, tmp_path=None, masked=("Private",), node="n", **config):
        self.detector, self.clock, self.t = Boxes(), 0.0, MemoryTransport()
        self.cam = CameraAdapter("cam", node, {"source": "file.mp4", "hit_period_s": 1.0, "zones": [YARD], **config},
                                 detector=self.detector)
        self.cam._open = lambda: setattr(self.cam, "_file", self)
        self.cam._blackout = lambda frame, masks: frame
        self.state = RemoteState(str(tmp_path / "remote.json") if tmp_path else None)
        self.node = EdgeNode(node, [self.cam], PrivacyFilter(PrivacyPolicy("production", frozenset(masked)), node),
                             Spool(), self.t, remote=RemoteControl(KEY, self.state),
                             command_clock=lambda: T0 + timedelta(hours=12, seconds=self.clock))
        self.node.start()

    def read(self):
        return True, "a picture"

    def release(self):
        pass

    def tick(self, *boxes, seconds=0.125, raw=None, kind="person"):
        self.clock += seconds
        self.detector.found = [Detection(kind, b, 0.9) for b in boxes]
        if raw is not None:
            self.t.commands.append(raw)
        before = len(self.t.log)
        self.node.tick(T0 + timedelta(hours=12, seconds=self.clock))
        return [json.loads(p) for _, p in self.t.log[before:]]

    def push(self, settings, seq):
        got = self.tick(raw=wire(settings, seq, expires=T0 + timedelta(hours=13)))
        return next((e["metadata"]["result"], e["metadata"].get("reason")) for e in got
                    if e["event_type"] == "node.command"), got

    def walk(self, y0=0.4, y1=0.85, steps=32, x=0.5, **kw):
        out = []
        for k in range(steps):
            y = y0 + (y1 - y0) * k / (steps - 1)
            out += self.tick((x - 0.05, y - 0.3, x + 0.05, y), **kw)
        return out

    def over(self):
        return self.tick(seconds=30) + self.tick()


def seen(events):
    return [(e["event_type"], e["zone"], e["metadata"]) for e in events if ".crossed_" in e["event_type"]]


def lines_said(events):
    """Without the number of zones, which travels as an event of this type too."""
    return [(e["zone"], e["metadata"]) for e in events
            if e["event_type"] == "sensor.lines" and "zones" not in e["metadata"]]


def zones_said(events):
    return [e["metadata"]["zones"] for e in events if "zones" in e["metadata"]]


def test_a_camera_tells_a_passage_with_the_name_of_the_line_and_the_time_of_the_step():
    rig = Rig(lines=[GATE])
    first = rig.tick()
    assert lines_said(first) == [(None, {"count": 1}), ("Gate", {"points": [0.1, 0.6, 0.9, 0.6]})]
    assert zones_said(first) == [1]
    assert all(e["retention_category"] == "standard" and e["privacy_class"] == "operational" for e in first
               if e["event_type"] == "sensor.lines")
    got = rig.walk(kind="vehicle") + rig.over()
    assert seen(got) == [("vision.vehicle.crossed_in", "Gate", {})]
    (e,) = [e for e in got if ".crossed_" in e["event_type"]]
    assert e["privacy_class"] == "sensitive" and e["retention_category"] == "standard" and e["confidence"] == 1.0
    assert violation(e) is None and T0 + timedelta(hours=12, seconds=1.7) < _time(e) < T0 + timedelta(
        hours=12, seconds=2.1)
    assert {e["event_type"] for e in got} >= {"vision.vehicle.entered", "vision.vehicle.exited"}


def _time(e):
    from signalweave_events import parse_ts
    return parse_ts(e["timestamp"])


def _plain(events):
    """Without what differs from run to run: random ids, and how long a poll took."""
    return [{**e, "event_id": 0, "metadata": {k: v for k, v in e["metadata"].items()
                                              if k not in ("track_id", "poll_ms")}}
            for e in events]


def test_a_line_adds_events_and_changes_no_other():
    without, with_line = (rig.tick() + rig.walk() + rig.walk(0.85, 0.4) + rig.over()
                          for rig in (Rig(), Rig(lines=[GATE])))
    assert not [e for e in without if e["event_type"] in CROSSINGS]
    said = lines_said(without)
    assert said and all(line == (None, {"count": 0}) for line in said)  # that it can count at lines, and has none
    assert [e["event_type"] for e in with_line if ".crossed_" in e["event_type"]] == [
        "vision.person.crossed_in", "vision.person.crossed_out"]
    without = [e for e in without if e["event_type"] != "sensor.lines"]
    assert _plain(without) == _plain([e for e in with_line if e["event_type"] not in (*CROSSINGS, "sensor.lines")])


def test_lines_are_pushed_kept_over_a_restart_and_taken_away(tmp_path):
    rig = Rig(tmp_path)
    rig.tick()
    assert "lines" not in RemoteState(str(tmp_path / "remote.json")).__dict__["lines"]
    answer, got = rig.push({"lines": {"cam": [GATE]}}, 5)
    assert answer == ("applied", None) and lines_said(got + rig.tick())[1][0] == "Gate"
    assert [n for n, _ in rig.cam.describe_zones()] == ["Yard"]
    again = Rig(tmp_path)
    assert again.cam.describe_lines() == [("Gate", [0.1, 0.6, 0.9, 0.6])]
    assert seen(again.walk() + again.over()) == [("vision.person.crossed_in", "Gate", {})]
    answer, got = again.push({"lines": {"cam": []}}, 6)
    assert answer == ("applied", None) and lines_said(got + again.tick()) == [(None, {"count": 0})]
    # an empty list also takes away what stands in edge.toml
    assert Rig(tmp_path, lines=[GATE]).cam.describe_lines() == []


def test_a_node_without_lines_writes_the_file_it_always_wrote(tmp_path):
    rig = Rig(tmp_path)
    assert rig.push({"zones": {"cam": [YARD]}}, 5)[0] == ("applied", None)
    assert not {"lines", "option_lines"} & json.loads((tmp_path / "remote.json").read_text()).keys()


def test_a_damaged_file_brings_no_line(tmp_path):
    for lines in ([GATE], {"cam": [GATE, GATE]}, {"cam": "x"}):
        (tmp_path / "remote.json").write_text(json.dumps({"lines": lines}))
        assert RemoteState(str(tmp_path / "remote.json")).lines == {}


@pytest.mark.parametrize("settings", [
    {"lines": {"cam": [{**GATE, "name": "Yard"}]}},  # the name of a zone it has
    {"lines": {"cam": [{**GATE, "name": "Private"}]}},  # of a masked one
    {"zones": {"cam": [{**YARD, "name": "Old"}]}},  # a zone with the name of a line it has
    {"lines": {"other": [GATE]}}, {"lines": {"cam": [GATE]}, "zones_for": {"cam": "night"}},
    {"zones": {"cam": [{**YARD, "name": "New"}]}, "lines": {"cam": [{**GATE, "name": "Private"}]}},
])
def test_a_push_is_applied_whole_or_not_at_all(settings):
    old = {**GATE, "name": "Old"}
    rig = Rig(lines=[old])
    assert rig.push(settings, 5)[0] == ("rejected", "invalid_setting")
    assert [n for n, _ in rig.cam.describe_lines()] == ["Old"] and [n for n, _ in rig.cam.describe_zones()] == ["Yard"]


def test_names_are_held_against_what_the_camera_will_have():
    rig = Rig(lines=[GATE])
    both = {"zones": {"cam": [{**YARD, "name": "Gate"}]}, "lines": {"cam": [{**GATE, "name": "Yard"}]}}
    assert rig.push(both, 5)[0] == ("applied", None)
    assert [n for n, _ in rig.cam.describe_lines()] == ["Yard"] and [n for n, _ in rig.cam.describe_zones()] == ["Gate"]


def test_what_was_saved_gives_way_to_a_zone_of_the_same_name(tmp_path, caplog):
    assert Rig(tmp_path).push({"lines": {"cam": [GATE]}}, 5)[0] == ("applied", None)
    rig = Rig(tmp_path, zones=[{**YARD, "name": "Gate"}])
    assert rig.cam.describe_lines() == [] and "saved lines for cam are not valid any more" in caplog.text
    # and a line of edge.toml to a zone that was sent
    (tmp_path / "remote.json").unlink()
    assert Rig(tmp_path).push({"zones": {"cam": [{**YARD, "name": "Gate"}]}}, 6)[0] == ("applied", None)
    rig = Rig(tmp_path, lines=[GATE])
    assert rig.cam.describe_lines() == [] and "counts at no line" in caplog.text
    # a name that was masked since is not used either
    (tmp_path / "remote.json").unlink()
    assert Rig(tmp_path).push({"lines": {"cam": [GATE]}}, 7)[0] == ("applied", None)
    assert Rig(tmp_path, masked=("Gate",)).cam.describe_lines() == []


def test_a_camera_that_looks_for_motion_has_no_lines(caplog):
    rig = Rig(detector="motion", lines=[GATE])
    assert rig.cam.describe_lines() == [] and "counts at no line" in caplog.text
    assert lines_said(rig.tick()) == [] and rig.push({"lines": {"cam": [GATE]}}, 5)[0] == ("rejected", "unsupported")
    with pytest.raises(ValueError):
        rig.cam.check_remote("lines", [GATE])
    with pytest.raises(ValueError):
        CameraAdapter("cam", "n", {"source": 0, "zones": [YARD], "lines": [{**GATE, "name": "Yard"}]})


def test_what_was_begun_before_a_push_or_a_stop_is_not_counted_after_it():
    rig = Rig(lines=[GATE])
    rig.walk(0.4, 0.7, 22)
    rig.push({"lines": {"cam": [{**GATE, "points": [[0.1, 0.61], [0.9, 0.61]]}]}}, 5)
    assert seen(rig.walk(0.71, 0.85, 20) + rig.over()) == []
    rig = Rig(lines=[GATE])
    rig.walk(0.4, 0.7, 22)
    rig.cam.stop()
    assert all(t.walk is None for t in rig.cam.tracker.tracks)
    assert [e.event_type for e in rig.cam.last_events() if ".crossed_" in e.event_type] == []
    # the same line sent again is no change
    rig = Rig(lines=[GATE])
    got = rig.walk(0.4, 0.7, 22)
    got += rig.push({"lines": {"cam": [GATE]}}, 5)[1]
    assert seen(got + rig.walk(0.71, 0.85, 20) + rig.over()) == [("vision.person.crossed_in", "Gate", {})]


@pytest.mark.parametrize("sideways", [False, True])
def test_a_node_that_stops_tells_nothing_that_is_under_way_and_nothing_twice(tmp_path, sideways):
    """It is stopped after each picture of a passage, and the next run sees the rest of it. `sideways`: with a gap, in
    which the tracker waits to say that it is the same, and a stop ends the wait."""
    line = {"name": "Gate", "points": [[0.5, 0.1], [0.5, 0.95]]} if sideways else GATE
    boxes = [(x - 0.05, 0.4, x + 0.05, 0.8) if sideways else (0.45, y - 0.3, 0.55, y)
             for x, y in ((0.05 + 0.3 * k / 8, 0.4 + 0.45 * k / 31) for k in range(32))]
    if sideways:
        boxes[10:14] = [None] * 4
    boxes += boxes[-1:] * 12  # and stays there, so that the passage is told before the last stops
    ends = []
    for last in range(1, len(boxes) + 1):
        told = []
        for run, part in enumerate((boxes[:last], boxes[last:])):
            rig = Rig(lines=[line])
            path = str(tmp_path / f"{last}-{run}.db")
            rig.node.spool = Spool(path)
            for box in part:
                told += rig.tick(*([box] if box else []))
            told += rig.over() if run else []
            before = len(seen(told))
            rig.node.stop(T0 + timedelta(hours=12, seconds=rig.clock))
            spool = Spool(path)  # what the next run would send
            told += [json.loads(body) for _, body in spool.pending()]
            spool.finish()
            assert sideways or len(seen(told)) == before  # nobody had to be waited for: nothing comes with the stop
        ends.append(len(seen(told)))
    assert set(ends) == {0, 1} and ends[0] == ends[-1] == 1, ends  # lost in between, and never told twice


# -- what must never be told -------------------------------------------------------------------------------------------
def _private(y0, y1):
    return {"name": "Private", "polygon": [[0, y0], [1, y0], [1, y1], [0, y1]]}


@pytest.mark.parametrize("where", [{"zones": [_private(0.7, 1), YARD]}, {"masks": [{**_private(0.7, 1), "name": "m"}]},
                                   {"zones": [_private(0.55, 0.65), YARD]}])
def test_a_passage_into_a_hidden_place_leaves_no_trace(where, caplog):
    caplog.set_level(logging.DEBUG)
    rig = Rig(lines=[GATE], **where)
    got = rig.tick() + rig.walk() + rig.over() + rig.walk(0.85, 0.4) + rig.over()
    assert seen(got) == [] and "Private" not in json.dumps(got)
    said = [r.getMessage() for r in caplog.records if "line" in r.getMessage()]
    assert said == ["cam: a line touches a hidden place, or is above one: not everybody is counted there"]
    # the server is not told either: the push is taken as any other
    assert rig.push({"lines": {"cam": [GATE]}}, 5)[0] == ("applied", None)


def test_the_note_about_a_hidden_place_is_only_written_for_one(caplog):
    Rig(lines=[GATE])
    Rig(lines=[GATE], zones=[_private(0.1, 0.4), YARD])
    Rig(zones=[_private(0.7, 1), YARD])
    assert "hidden place" not in caplog.text


def test_the_note_is_also_written_after_a_push(caplog, logged):
    rig = Rig(zones=[_private(0.7, 1), YARD])
    assert rig.push({"lines": {"cam": [GATE]}}, 5)[0] == ("applied", None) \
        and sum("hidden place" in r.getMessage() for name in ("signalweave.camera", "signalweave.edge")
                for r in logged(name)) == 1
    caplog.clear()
    cam = CameraAdapter("cam", "n", {"source": 0, "zones": [_private(0.7, 1), YARD]})
    cam.protected_zones = frozenset({"Private"})
    cam.apply_remote("lines", [{**GATE, "points": [[0.123456, 0.6], [0.9, 0.6]]}])
    assert "hidden place" not in caplog.text and "0.123" not in caplog.text
    assert logged("signalweave.camera") == [] and cam.describe_lines() == [("Gate", [0.1235, 0.6, 0.9, 0.6])]


def test_what_was_held_back_is_told_before_the_lines_change():
    """Somebody passes the line fast and sideways, with a gap. The tracker waits to say that it is the same."""
    upright = {"name": "Gate", "points": [[0.5, 0.1], [0.5, 0.95]]}
    for a in (1.0, 1.2, 1.3):
        rig = Rig(zones=[{"name": "All", "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]]}], lines=[upright])
        got, pushed = [], False
        for k in range(32):
            t = k / 8
            x = 0.05 + 0.3 * t
            got += rig.tick(*([] if a <= t < a + 0.6 else [(x - 0.05, 0.4, x + 0.05, 0.8)]))
            if not pushed and any(tr.after for tr in rig.cam.tracker.tracks):
                pushed = True
                got += rig.push({"lines": {"cam": [GATE]}}, 5)[1]
                assert not any(tr.after for tr in rig.cam.tracker.tracks)
        assert pushed and not [e for e in seen(got) if e[0].endswith("_in")], a


def test_a_masked_name_never_leaves_the_node_not_even_as_a_number():
    rig = Rig(lines=[GATE, {**GATE, "name": "Private"}])
    got = rig.tick() + rig.walk() + rig.over()
    assert lines_said(got) == [(None, {"count": 1}), ("Gate", {"points": [0.1, 0.6, 0.9, 0.6]})]
    assert len(seen(got)) == 1 and "Private" not in json.dumps(got)
    assert set(zones_said(got)) == {len({e["zone"] for e in got if e["event_type"] == "sensor.zones"})}
    only = Rig(lines=[{**GATE, "name": "Private"}])
    assert lines_said(only.tick()) == lines_said(Rig().tick()) == [(None, {"count": 0})]


def test_a_zone_that_the_filter_refuses_is_not_counted():
    """Else no report of the camera would ever be whole, and its zones could not be changed."""
    round_one = {"name": "Round", "polygon": [[0.5, k / 2000] for k in range(1100)]}
    got = Rig(zones=[YARD, round_one]).tick()
    assert [e["zone"] for e in got if e["event_type"] == "sensor.zones"] == ["Yard"]
    assert zones_said(got) == [1]


def test_a_camera_that_nobody_told_what_is_hidden_counts_nothing():
    rig = Rig(lines=[GATE])
    del rig.cam.protected_zones
    assert seen(rig.walk() + rig.over()) == [] and rig.cam.tracker.lines.hidden is None


# -- the simulator -----------------------------------------------------------------------------------------------------
def _simulated(**config):
    cam, out = SimVision("cam", "n", {"seed": 3, **config}), []
    for minute in range(0, 1440 * 2, 5):
        out += [e.to_dict() for e in cam.poll(T0 + timedelta(minutes=minute))]
    return out


def test_a_simulated_visit_passes_the_line_before_and_after_it_and_nothing_else_changes():
    plain, lined = _simulated(), _simulated(lines=[GATE])
    crossings = [e for e in lined if ".crossed_" in e["event_type"]]
    rest = [e for e in lined if ".crossed_" not in e["event_type"]]
    assert [{**e, "event_id": 0} for e in rest] == [{**e, "event_id": 0} for e in plain]
    assert all(e["provenance"]["synthetic"] is True and e["metadata"] == {} and violation(e) is None for e in crossings)
    ways = {"vision.vehicle.entered": ("in", -4), "vision.vehicle.exited": ("out", 4)}
    want = sorted((f"vision.vehicle.crossed_{way}", _time(e) + timedelta(seconds=s)) for e in plain
                  if e["event_type"] in ways for way, s in [ways[e["event_type"]]])
    got = sorted((e["event_type"], _time(e)) for e in crossings)
    assert {(e["confidence"], e["timestamp_uncertainty_ms"]) for e in crossings} == {(1.0, 200.0)}
    assert got and set(got) <= set(want) and len(want) - len(got) <= 1  # the last one may still be on its way
    cam = SimVision("cam", "n", {})
    assert cam.describe_lines() == []
    cam.apply_remote("lines", [GATE])
    assert cam.describe_lines() == [("Gate", [0.1, 0.6, 0.9, 0.6])]
    for ask in (cam.apply_remote, cam.check_remote, Rig().cam.check_remote, Rig().cam.apply_remote):
        with pytest.raises(ValueError, match="cannot be changed remotely"):
            ask("masks", [YARD])
        with pytest.raises(ValueError):
            ask("lines", [GATE, GATE])


def test_what_a_simulator_forgets_at_an_outage():
    cam = SimVision("cam", "n", {"seed": 3, "lines": [GATE]})
    events, minute = [], 0
    while not any(e.event_type == "vision.vehicle.exited" for e in events):
        minute += 1
        events = cam.poll(T0 + timedelta(minutes=minute))
    now = T0 + timedelta(minutes=minute)
    cam._leaving, cam._inside = [now + timedelta(seconds=1)], {"in"}
    later = (now + timedelta(hours=1), "vision.person.detected", {"track_id": "p"}, "walkway")
    out = (now, "vision.vehicle.exited", {"track_id": "in"}, "driveway")
    cam._pending = [later, out, (now, "vision.vehicle.exited", {"track_id": "other"}, "driveway"),
                    (now, "vision.person.detected", {"track_id": "in"}, "walkway")]
    cam.on_outage(now)
    assert cam._leaving == [] and cam._pending == [later, out]
    tomorrow = SimVision("cam", "n", {"seed": 3})
    tomorrow.on_outage(T0)
    assert tomorrow._pending and tomorrow._pending == [p for p in tomorrow._pending if p[0] > T0]


def test_a_simulated_outage_hides_passages():
    entered = [_time(e) for e in _simulated() if e["event_type"] == "vision.vehicle.entered"][0]
    gone = [(entered - timedelta(minutes=2)).isoformat(), (entered + timedelta(minutes=3)).isoformat()]
    cam, out = SimVision("cam", "n", {"seed": 3, "lines": [GATE], "outages": [gone]}), []
    for minute in range(0, 1440):
        try:
            out += cam.poll(T0 + timedelta(minutes=minute))
        except RuntimeError:
            pass
    from signalweave_events import parse_ts
    begin, end = map(parse_ts, gone)
    assert not [e for e in out if ".crossed_" in e.event_type and begin <= parse_ts(e.timestamp) <= end]


# -- core --------------------------------------------------------------------------------------------------------------
@pytest.fixture
def site():
    s = Site()
    yield s
    s.core.close()


POINTS = [0.1, 0.6, 0.9, 0.6]


def describe(site, when, *zones, lines=(), count=None, points=None, **kw):
    site.describe(when, *zones, **kw)
    if lines or count is not None:
        site.put("sensor.lines", when, {"count": len(lines) if count is None else count}, **kw)
    for name in lines:
        site.put("sensor.lines", when, {"points": (points or {}).get(name, POINTS)}, zone=name, **kw)


def cross(site, when, way="in", kind="person", line="Gate", **kw):
    site.put(f"vision.{kind}.crossed_{way}", when, {}, zone=line, **kw)


def test_reports_of_lines_are_kept_as_short_as_those_of_zones(site):
    describe(site, 0, "Porch", lines=["Gate"])
    assert {r for (r,) in site.core.db.execute(
        "SELECT retention FROM events WHERE event_type IN ('sensor.lines', 'sensor.zones')")} == {"short"}
    site.core.db.execute("SELECT 1")
    where, args = site.core._sweep_where("short", 7, at(24 * 8))
    left = site.core.db.execute(f"SELECT COUNT(*) FROM events WHERE {where}", args).fetchone()[0]
    assert left == 4


def test_a_change_of_a_line_is_a_change_of_the_setup_and_none_is_when_there_never_was_one(site):
    site.beats(0, 12)
    describe(site, 0, "Porch")
    describe(site, 1, "Porch")
    describe(site, 2, "Porch", lines=["Gate"])
    describe(site, 3, "Porch", lines=["Gate"])
    describe(site, 4, "Porch", lines=["Gate"], points={"Gate": [*POINTS[2:], *POINTS[:2]]})  # turned round
    describe(site, 5, "Porch", lines=["Gate", "Back"], count=3)  # a part is missing: not read
    describe(site, 6, "Porch")
    site.look(12)
    changes = [(c["what"], c["zone"], c["at"]) for c in site.ask(0, 12).changes][::-1]
    assert changes == [("first_report", None, stamp(0)), ("line_added", "Gate", stamp(2)),
                    ("line_shape", "Gate", stamp(4)), ("line_not_reported", "Gate", stamp(6))]
    (entry,) = cameras.load(site.core)["cameras"]
    assert "lines" not in entry["setup"] and set(entry["setup"]) == {*cameras.SAYS, "since"}
    records = [json.loads(d) for (d,) in site.core.db.execute("SELECT detail FROM audit WHERE kind='sensor.setup'")]
    assert "lines" not in records[0]["was"] and records[0]["lines"] == {"Gate": line_hash("Gate", POINTS)}
    assert str(POINTS[0]) not in json.dumps(records)
    assert line_hash("Gate", POINTS) != line_hash("Gate", [*POINTS[2:], *POINTS[:2]]) != line_hash("Back", POINTS)


def test_a_name_that_goes_from_a_zone_to_a_line_is_both_changes(site):
    site.beats(0, 5)
    describe(site, 0, "Gate")
    describe(site, 2, lines=["Gate"])
    site.look(5)
    assert {(c["what"], c["zone"]) for c in site.ask(1, 5).changes} == {
        ("zone_not_reported", "Gate"), ("line_added", "Gate")}


def test_what_was_watched_of_a_line_is_not_known_before_and_after_it_was_there(site):
    site.beats(0, 12)
    describe(site, 0, "Porch")
    for hour in range(4, 13):
        describe(site, hour, "Porch", lines=["Gate"] if hour < 8 else [])
    site.look(12)
    cov = site.ask(0, 12)
    assert list(cov.lines) == ["Gate"] and list(cov.zones) == ["Porch"] == list(cov.to_list)
    assert cov.lines_to_list == ("Gate",)
    assert told(cov.of_line("Gate")) == [(0, 4, "line_not_reported"), (4, 7, "watched"),
                                         (7, 12, "line_not_reported")]
    assert told(cov.site) == [(0, 12, "watched")]
    viewer = site.ask(0, 12, viewer_zones=(("n1", "porch", "Gate"), ("n1", "porch", "Porch")))
    assert viewer.lines is None and viewer.lines_to_list == ("Gate",) and viewer.to_list == ("Porch",)


def test_every_figure_of_before_is_the_same_with_passages():
    def figures(crossing):
        site = Site()
        try:
            site.beats(0, 60)
            for hour in range(0, 60):
                describe(site, hour, "Porch")
            for hour in (30, 40.5, 50):
                site.car(hour, "Porch")
            if crossing:
                for hour in (2, 29, 41, 55):
                    cross(site, hour, line="Porch")
            site.look(60)
            a = arrivals(site.core, at(0), at(60), UTC, False)
            rows = totals(site.core, periods(T0.date(), (T0 + 60 * H).date(), "day", at(60), UTC), at(60), UTC, False)
            rows = [row for row in rows if row["area"] != "line"]
            return a.daily, a.skip, a.events and [e["timestamp"] for e in a.events], zone_counts(a.events), rows, \
                coverage_json(a, UTC), lines_json(a, UTC)
        finally:
            site.core.close()
    plain, crossed = figures(False), figures(True)
    assert plain[:-1] == crossed[:-1] and plain[-1] == {} and "lines" not in plain[-2]
    assert crossed[-1]["Porch"]["total"]["people_in"] == 4


def test_passages_by_day_line_kind_and_way():
    def e(kind, when, zone="Gate"):
        return {"event_type": kind, "timestamp": stamp(when), "zone": zone, "metadata": {}, "event_id": str(when)}
    events = [e("vision.person.crossed_in", 1), e("vision.person.crossed_in", 1), e("vision.person.crossed_out", 23.5),
              e("vision.vehicle.crossed_in", 25), e("vision.animal.crossed_out", 25, "Back"),
              e("vision.person.crossed_in", 3, None), e("vision.person.entered", 3), e("vision.package.crossed_in", 3),
              e("audio.person.crossed_in", 3), e("vision.person.crossed_over", 3)]
    assert crossings_by_day(events) == {
        ("2026-12-01", "Gate", "person", "in"): 2, ("2026-12-01", "Gate", "person", "out"): 1,
        ("2026-12-02", "Gate", "vehicle", "in"): 1, ("2026-12-02", "Back", "animal", "out"): 1}
    east = timezone(timedelta(hours=2))
    assert crossings_by_day(events, east)["2026-12-02", "Gate", "person", "out"] == 1
    only = [x for x in events if ".crossed_" in x["event_type"]]
    assert set(arrivals_by_day(only).values()) == {0} and zone_counts(only) == {} and not visits_by_day(only)


def test_the_summary_of_a_line_says_none_where_nobody_watched(site):
    site.beats(0, 30)
    for hour in (0, 10, 20, 30):
        describe(site, hour, "Porch", lines=["Gate", "Back"])
    cross(site, 5)
    cross(site, 26, "out", "vehicle")
    site.look(31)
    lines = lines_json(arrivals(site.core, at(0), at(31), UTC, False), UTC)
    assert list(lines) == ["Back", "Gate"]
    assert lines["Gate"]["total"] == {"people_in": 1, "people_out": 0, "vehicles_in": 0, "vehicles_out": 1,
                                      "animals_in": 0, "animals_out": 0}
    assert lines["Gate"]["today"]["vehicles_out"] == 1 and lines["Gate"]["today"]["people_in"] == 0
    assert {d: n["people_in"] for d, n in lines["Gate"]["by_day"].items()} == {"2026-12-01": 1, "2026-12-02": 0}
    assert lines["Back"]["by_day"] == {} and lines["Back"]["total"]["people_in"] == 0
    later = lines_json(arrivals(site.core, at(0), at(24 * 4), UTC, False), UTC)  # the camera has been silent for days
    assert "gone" not in later["Gate"]
    assert set(later["Gate"]["today"].values()) == {None} and later["Gate"]["total"]["people_in"] == 1


def test_a_viewer_sees_a_passage_only_while_the_line_is_reported(site):
    rules = AlertRules(site.core)
    for hour in range(0, 10):
        site.beats(hour, hour + 0.95)
        describe(site, hour, "Porch", lines=["Gate"])
    assert rules.zones_shown(at(9.1)) == {("n1", "porch", "Porch"), ("n1", "porch", "Gate")}
    assert rules.names_in_use(at(9.1)) == ({"Porch"}, {"Gate"})
    describe(site, 10, "Porch")
    assert rules.zones_shown(at(10.1)) == {("n1", "porch", "Porch")}
    assert rules.names_in_use(at(10.1)) == ({"Porch"}, set())


def test_a_camera_that_says_it_has_no_line_is_described_whole(site):
    site.beats(0, 3)
    describe(site, 0, "Porch", count=0)
    describe(site, 1, "Porch", lines=["Gate"])
    describe(site, 2, "Porch", count=0)
    site.look(3)
    assert AlertRules(site.core).zones_described(at(3))["n1", "porch"][1] is True
    assert [(c["what"], c["at"]) for c in site.ask(0, 3).changes] == [
        ("line_not_reported", stamp(2)), ("line_added", stamp(1)), ("first_report", stamp(0))]


def test_a_long_name_is_kept_whole(site):
    name = "L" * 32  # the longest there is
    site.beats(0, 2)
    describe(site, 0, lines=[name])
    site.look(2)
    (entry,) = cameras.load(site.core)["cameras"]
    assert entry["setup"]["lines"] == {name: line_hash(name, POINTS)} and len(line_hash(name, POINTS)) == 12
    assert cameras.line_names(site.core) == {("n1", "porch", name)}


def test_a_description_with_a_part_missing_is_not_certain(site):
    rules = AlertRules(site.core)
    site.beats(0, 2)
    describe(site, 1, "Porch", lines=["Gate"], count=2)
    assert rules.zones_described(at(1.01))["n1", "porch"][1] is False
    describe(site, 1.5, "Porch", lines=["Gate", "Back"])
    said, certain = rules.zones_described(at(1.51))["n1", "porch"]
    assert certain and [e["zone"] for e in said] == ["Porch", "Gate", "Back"]


def _rule(kind, zone):
    return {"kind": "activity", "type": kind, "zone": zone, "days": [0], "start": 0, "end": 0, "source": "all",
            "cooldown": 30, "enabled": True}


def test_a_rule_goes_by_a_line_or_a_zone_and_never_by_the_other(site):
    assert set(CROSSINGS) <= set(ACTIVITY_TYPES)
    for kind, zone in (("vision.person.crossed_in", "Gate"), ("vision.person.entered", "Porch"),
                       ("vision.person.crossed_in", None), ("contact.state", "Porch"),
                       ("vision.person.crossed_out", "Both"), ("vision.person.exited", "Both")):
        assert check(_rule(kind, zone), {"Porch", "Both"}, {"Gate", "Both"})["zone"] == zone
    for kind, zone in (("vision.person.crossed_in", "Porch"), ("vision.person.entered", "Gate")):
        with pytest.raises(ValueError, match="a line goes with"):
            check(_rule(kind, zone), {"Porch"}, {"Gate"})
    with pytest.raises(ValueError, match="reports a line of that name"):
        check(_rule("vision.person.crossed_in", "Gone"), {"Porch"}, {"Gate"})
    with pytest.raises(ValueError, match="reports a zone of that name"):
        check(_rule("vision.person.entered", "Gone"), {"Porch"}, {"Gate"})
    rules = AlertRules(site.core)
    site.beats(0, 1)
    describe(site, 1, "Porch", lines=["Gate"])
    saved = rules.save(_rule("vision.person.crossed_in", "Gate"), at(1.01), at(1.01), "a")
    describe(site, 2, "Porch")
    off = {**_rule("vision.person.crossed_in", "Gate"), "enabled": False}
    assert rules.save(off, at(2.01), at(2.01), "a", saved["id"])["enabled"] is False  # keeps the line that is gone
    with pytest.raises(ValueError):
        rules.save(_rule("vision.person.entered", "Gate"), at(2.01), at(2.01), "a", saved["id"])


def test_a_deletion_by_the_name_of_a_line_takes_its_passages(site):
    from signalweave_core.privacy_surface import forget, forget_count
    describe(site, 0, "Porch", lines=["Gate"])
    cross(site, 1)
    site.car(1, "Porch")
    assert recorded_filters(site.core, zone="Gate") == {"zone": "Gate"}
    n = forget_count(site.core, zone="Gate")
    assert n["by_type"] == {"vision.person.crossed_in": 1}  # what a camera reports of itself stays, as with a zone
    assert forget(site.core, at(2), "a", expect=1, zone="Gate") == 1
    assert [t for (t,) in site.core.db.execute("SELECT event_type FROM events WHERE event_type LIKE 'vision.%'")] == [
        "vision.vehicle.entered"]
    assert site.core.db.execute("SELECT COUNT(*) FROM events WHERE event_type='sensor.lines'").fetchone() == (2,)


# -- a zone and a line of one name on two cameras, and what was deleted ------------------------------------------------
def _day(site, day, now=48, **kw):
    """(vehicles, seconds that some camera watched) of the zone "Drive" on that day."""
    rows = totals(site.core, periods(T0.date(), (T0 + now * H).date(), "day", at(now), UTC), at(now), UTC, False, **kw)
    (row,) = [r for r in rows if (r["area"], r["zone"], r["period"]) == ("zone", "Drive", day)]
    return row["vehicles"], row["some_s"], row["setup_changes"]


@pytest.mark.parametrize("name", ["Gate", "Drive"])
def test_a_line_does_not_watch_a_zone_of_its_name_on_another_camera(site, name):
    """The camera with the zone dies at hour 12. The other one goes on, and has a line."""
    site.beats(0, 12)
    site.beats(0, 48, sensor="back")
    for hour in range(0, 48, 6):
        if hour < 12:
            describe(site, hour, "Drive")
        describe(site, hour, "Yard", lines=[name] if hour else [], sensor="back")
    site.look(48)
    assert _day(site, "2026-12-02") == (None, 0, []) and _day(site, "2026-12-01")[0] == 0
    assert "line_added" not in _day(site, "2026-12-01")[2]
    shown = tuple(("n1", sensor, zone) for sensor, zone in (("porch", "Drive"), ("back", "Yard"), ("back", name)))
    assert _day(site, "2026-12-02", viewer_zones=shown)[:2] == (None, 0)
    cov = site.ask(0, 48)
    if name == "Drive":
        assert told(cov.of_line("Drive"))[-1] == (6, 48, "watched")
        assert {s for s in site.ask(24, 48, types=("vision.person.crossed_in",), zone="Drive").sensors} == {
            ("n1", "back")}
        assert ("n1", "back") not in site.ask(24, 48, types=("vision.person.entered",), zone="Drive").sensors
        # a list of everything of that name has the events of both
        assert set(site.ask(0, 48, types=EVERYTHING, others=True, zone="Drive").sensors) == {
            ("n1", "back"), ("n1", "porch")}
        by_line = site.ask(0, 48, types=("vision.person.crossed_in",), zone="Drive").changes
        assert {c["what"] for c in by_line if c["zone"]} == {"line_added"}


def test_a_zone_does_not_watch_a_line_of_its_name_on_another_camera(site):
    site.beats(0, 24)
    site.beats(0, 24, sensor="back")
    for hour in range(0, 24, 3):
        describe(site, hour, "Porch", lines=["Gate"] if hour < 9 else [])
        describe(site, hour, "Gate", sensor="back")
    site.look(24)
    cov = site.ask(0, 24)
    assert told(cov.of_line("Gate")) == [(0, 6, "watched"), (6, 24, "line_not_reported")]
    assert told(cov.of_zone("Gate")) == [(0, 24, "watched")] and told(cov.lines["Gate"]) == told(cov.of_line("Gate"))
    lines = lines_json(arrivals(site.core, at(12), at(24), UTC, False), UTC)
    assert "Gate" not in lines or set(lines["Gate"]["total"].values()) == {None}
    viewer = site.ask(12, 24, viewer_zones=(("n1", "back", "Gate"), ("n1", "porch", "Porch")))
    assert viewer.lines_to_list == () and told(viewer.of_line("Gate")) == [(12, 24, "no_camera")]
    assert told(viewer.of_zone("Gate")) == [(12, 24, "watched")]


def test_a_simulated_line_stands_in_only_while_no_real_camera_has_a_line(site):
    site.beats(0, 12)
    site.beats(0, 12, sensor="sim", synthetic=True)
    describe(site, 0, "Gate")  # a real one, with a zone of that name
    describe(site, 0, lines=["Gate"], sensor="sim", synthetic=True)
    site.look(12)
    for zone in ("Gate", None):
        cov = site.ask(0, 12, types=("vision.person.crossed_in",), zone=zone)
        assert set(cov.sensors) == {("n1", "sim")} and told(cov.site) == [(0, 12, "watched")]
    describe(site, 12.5, "Porch", lines=["Back"])
    site.beats(12.5, 24)
    site.look(24)
    assert ("n1", "porch") in site.ask(0, 24, types=("vision.person.crossed_in",)).sensors


def test_passages_were_watched_only_while_a_camera_had_a_line(site):
    """A list of one kind of passage, without the name of a line."""
    site.beats(0, 24)
    site.beats(0, 24, sensor="back")
    for hour in range(0, 25, 4):
        describe(site, hour, "Porch", lines=["Gate"] if 8 <= hour < 16 else [])
        describe(site, hour, "Yard", sensor="back")
    site.look(24)
    kind = ("vision.person.crossed_in",)
    assert told(site.ask(0, 24, types=kind).site) == [
        (0, 8, "line_not_reported"), (8, 12, "watched"), (12, 24, "line_not_reported")]
    assert set(site.ask(0, 24, types=kind).sensors) == {("n1", "porch")}
    assert told(site.ask(0, 24, types=("vision.person.entered",)).site) == [(0, 24, "watched")]
    assert told(site.ask(0, 24, types=("vision.",)).site) == [(0, 24, "watched")]
    # a viewer is not told when the line came: it is there now or it is not (as with a zone)
    describe(site, 24, "Porch", lines=["Gate"])
    shown = (("n1", "porch", "Porch"), ("n1", "porch", "Gate"), ("n1", "back", "Yard"))
    assert told(site.ask(0, 24, types=kind, viewer_zones=shown).site) == [(0, 24, "watched")]
    assert told(site.ask(0, 24, types=kind, viewer_zones=(shown[0], shown[2])).site) == [(0, 24, "no_camera")]


def test_no_passage_was_watched_where_there_never_was_a_line(site):
    site.beats(0, 24)
    describe(site, 0, "Porch")
    site.look(24)
    for kind in CROSSINGS:
        assert told(site.ask(0, 24, types=(kind,)).site) == [(0, 24, "no_camera")]
        assert told(site.ask(0, 24, types=(kind,), others=True).site) == [(0, 24, "no_camera")]


def test_rules_for_a_line_and_for_a_zone_ask_apart():
    kinds = ("vision.person.crossed_in", "vision.person.crossed_out", "vision.person.entered")
    rules = [{"source": "real", "zone": zone, "type": kind} for zone in ("Gate", None) for kind in kinds]
    assert sorted((s.zone or "", s.types) for s in AlertRules.scopes(rules, None)) == [
        ("", kinds[:2]), ("", kinds[2:]), ("Gate", kinds[:2]), ("Gate", kinds[2:])]


def test_rules_of_a_limited_account_stay_limited():
    """The places it was given, in their own type: a bare list of them would be that of an ordinary viewer."""
    rules = [{"source": "real", "zone": "Gate", "type": "vision.person.entered"}]
    given, viewer = Places((("n1", "porch", "Gate"),), (("n1", "porch", "Pool"),)), {("n1", "b", "Z"), ("n1", "a", "Z")}
    assert [s.viewer_zones for s in AlertRules.scopes(rules, given)] == [given]
    assert [s.viewer_zones for s in AlertRules.scopes(rules, viewer)] == [(("n1", "a", "Z"), ("n1", "b", "Z"))]


def test_rules_that_need_the_same_sensors_ask_together():
    """Kinds that cameras see are one question, and those of a contact another."""
    seen = ("vision.person.entered", "vision.person.exited", "vision.vehicle.entered")
    contact = next(t for t in ACTIVITY_TYPES if t.startswith("contact."))
    rules = [{"source": "real", "zone": "Porch", "type": kind} for kind in (*seen, contact)]
    assert [s.types for s in AlertRules.scopes(rules, None)] == [seen, (contact,)]


def _ten_days(site):
    site.beats(0, 240)
    for hour in range(0, 240, 12):
        describe(site, hour, "Porch", lines=["Gate"])
    for day in range(10):
        site.car(24 * day + 5, "Porch")
        cross(site, 24 * day + 6)
    site.look(240)


SHOWN = (("n1", "porch", "Porch"), ("n1", "porch", "Gate"))


@pytest.mark.parametrize("where, took", [
    ({"zone": "Gate"}, 10), ({"since": stamp(24 * 3 + 5.5), "until": stamp(96)}, 1)])
def test_forgotten_passages_leave_the_visits_known(site, where, took):
    from signalweave_core.privacy_surface import forget
    _ten_days(site)
    if "since" in where:  # nothing but the passage of that time, and no report
        site.core.db.execute("DELETE FROM events WHERE ts>=? AND ts<? AND event_type LIKE 'sensor.%'",
                             (where["since"], where["until"]))
    before = arrivals(site.core, at(0), at(240), UTC, False)
    assert forget(site.core, at(240), "a", expect=took, **where) == took
    (record,) = [json.loads(d) for (d,) in site.core.db.execute(
        "SELECT detail FROM audit WHERE kind='privacy.forgotten'")]
    assert record["crossings_only"] is True and "views_only" not in record
    after = arrivals(site.core, at(0), at(240), UTC, False)
    assert after.skip == before.skip and after.daily == before.daily
    assert told(after.coverage.site) == told(before.coverage.site)
    assert [r["vehicles"] for r in totals(site.core, periods(T0.date(), at(240).date(), "day", at(240), UTC), at(240),
                                          UTC, False) if r["zone"] == "Porch"] == [1] * 10
    # but the passages are not known any more
    assert "deleted" in {why for *_, why in told(after.coverage.of_line("Gate"))}
    if "zone" in where:
        assert set(lines_json(after, UTC)["Gate"]["total"].values()) == {None}
        assert told(site.ask(0, 240, types=("vision.person.crossed_in",)).site)[0] == (0, 240, "deleted")
        # a viewer is not told that it took passages alone
        assert told(site.ask(0, 240, types=COUNTED, viewer_zones=SHOWN).site) == [(0, 240, "other")]


def test_a_name_that_was_a_zone_and_a_line_takes_the_visits_along(site):
    from signalweave_core.privacy_surface import forget
    _ten_days(site)
    describe(site, 241, "Gate")
    site.car(241, "Gate")
    describe(site, 242, "Porch", lines=["Gate"])
    site.beats(240, 243)
    site.look(243)
    assert forget(site.core, at(243), "a", expect=11, zone="Gate") == 11
    (record,) = [json.loads(d) for (d,) in site.core.db.execute(
        "SELECT detail FROM audit WHERE kind='privacy.forgotten'")]
    assert "crossings_only" not in record
    assert "deleted" in {why for *_, why in told(site.ask(0, 243, types=COUNTED).site)}
    assert "other" in {why for *_, why in told(site.ask(0, 243, types=COUNTED, viewer_zones=SHOWN).site)}


def test_a_line_that_was_forgotten_together_with_visits_of_a_zone_elsewhere(site):
    """The name is a line here and a zone on another camera: the visits of this one are all there."""
    from signalweave_core.privacy_surface import forget
    _ten_days(site)
    site.beats(0, 240, sensor="back")
    describe(site, 0, "Gate", sensor="back")
    site.car(30, "Gate", sensor="back")
    site.look(240)
    assert forget(site.core, at(240), "a", expect=11, zone="Gate") == 11
    cov = site.ask(0, 240, types=COUNTED)
    assert {s.reason for s in cov.sensors["n1", "porch"]} == {None}
    assert "deleted" in {s.reason for s in cov.sensors["n1", "back"]}


def test_a_deleted_or_refused_kind_of_passage_is_no_matter_for_visits(site):
    _ten_days(site)
    kinds = [k for k in CROSSINGS if k.startswith("vision.person.")]
    with site.core.db:
        site.core._audit_row(at(239), "data.deleted", {"prefix": kinds[0], "types": [kinds[0]], "removed": 10,
                                                       "since": stamp(0), "until": stamp(200), "health": False})
        site.core._audit_row(at(100), "reject.invalid_label", {"node": "n1", "sensor": "porch", "event_type": kinds[1],
                                                               "day": "2026-12-03"})
    site.put("audit.privacy_drop", 24 * 4 + 1, {"reason": "invalid_label", "dropped_event_type": kinds[1]})
    site.look(240)
    assert told(site.ask(0, 240, types=COUNTED).site) == [(0, 240, "watched")]
    assert told(site.ask(0, 240, types=(kinds[1],)).site) == [
        (0, 48, "watched"), (48, 72, "refused"), (72, 96, "watched"), (96, 120, "refused"), (120, 240, "watched")]
    assert told(site.ask(0, 240, types=(kinds[0],)).site)[0] == (0, 200, "deleted")
    with site.core.db:  # a kind that is not registered here, of a newer node, may have been a visit
        site.core._audit_row(at(100), "reject.unregistered_event_type", {
            "node": "n1", "sensor": "porch", "event_type": "vision.person.waved", "day": "2026-12-08"})
    assert (168, 192, "refused") in told(site.ask(0, 240, types=COUNTED).site)


def test_what_a_record_of_forget_says_that_it_took(site):
    from signalweave_core.privacy_surface import forget
    _ten_days(site)
    assert forget(site.core, at(240), "a", expect=0, zone="Gone") == 0
    (record,) = [json.loads(d) for (d,) in site.core.db.execute(
        "SELECT detail FROM audit WHERE kind='privacy.forgotten'")]
    assert record["removed"] == 0 and not {"crossings_only", "views_only"} & set(record), "it took nothing"
    with site.core.db:
        site.core._audit_row(at(240), "privacy.forgotten", {
            "since": stamp(0), "until": stamp(200), "sensor": None, "zone": None, "removed": 3, "views_only": True})
    for types, want in (
            (COUNTED, "watched"), (("vision.person.crossed_in",), "watched"), (("sensor.view",), "deleted")):
        assert told(site.ask(0, 240, types=types).site)[0][2] == want, types


def test_lines_sent_before_a_choice_are_not_those_of_the_chosen_camera():
    core = CoreService()
    try:
        for settings in ({"lines": {"cam": [GATE], "other": [GATE]}, "zones": {"cam": [YARD]}},
                         {"options": {"cam": "night"}}):
            core.queue_command("n", settings, at(0), "a")
            core.db.execute("UPDATE node_commands SET state='applied'")
            core.db.commit()
        said = core.commanded_settings("n")
        assert said["zones"] == {} and said["lines"] == {"other": [GATE]}
    finally:
        core.close()


def test_what_a_figure_is_made_of():
    for types, kind, want in (
            (COUNTED, "vision.person.entered", True), (COUNTED, "vision.person.crossed_in", False),
            (("vision.",), "vision.person.crossed_in", True), (EVERYTHING, "vision.animal.crossed_out", True),
            (("vision.person.crossed_in",), "vision.person.crossed_in", True),
            (("vision.person.crossed_in",), "vision.person.crossed_out", False),
            (COUNTED, "vision.person.crossed_over", True), (COUNTED, "rf.band_power", False)):
        assert counts(types, kind) is want, (types, kind)


def test_a_passage_says_nothing_of_how_sure_the_detector_was():
    """The very same score at the zone and at the line would tie the two together."""
    rig = Rig(lines=[GATE, {"name": "Back", "points": [[0.1, 0.7], [0.9, 0.7]]}])
    detect = rig.detector.detect
    rig.detector.detect = lambda frame: [Detection(d.kind, d.box, 0.812) for d in detect(frame)]
    got = rig.walk() + rig.over()
    assert len(seen(got)) == 2 and {e["confidence"] for e in got if ".crossed_" in e["event_type"]} == {1.0}
    assert {e["confidence"] for e in got if e["event_type"].endswith(("entered", "exited"))} == {0.812}


@pytest.mark.parametrize("fails", ["describe_zones", "describe_lines", "apply_remote"])
def test_a_sensor_that_cannot_name_its_places_does_not_stop_the_node(tmp_path, monkeypatch, fails, caplog):
    rig = Rig(tmp_path)
    assert rig.push({"lines": {"cam": [GATE]}}, 5)[0] == ("applied", None)
    kept = getattr(CameraAdapter, fails)

    def broken(self, *a):
        if fails != "apply_remote" or a[0] == "lines":
            raise RuntimeError("a plugin's fault")
        return kept(self, *a)
    monkeypatch.setattr(CameraAdapter, fails, broken)
    rig.state.lines["cam"] = [{**GATE, "name": "Yard"}] if fails == "describe_lines" else [GATE]
    rig.node._save_state()
    again = Rig(tmp_path)
    assert "the lines of cam could not be restored: RuntimeError" in caplog.text and "plugin's fault" not in caplog.text
    assert again.tick() and again.state.lines["cam"]


def test_how_many_lines_and_zones_there_are_comes_before_the_zones(site):
    """So a report that is cut off after its first zone does not look like that of a camera without lines."""
    rig = Rig(lines=[GATE])
    kinds = [e["event_type"] for e in rig.tick() if e["event_type"] in ("sensor.adapter", "sensor.zones",
                                                                        "sensor.lines")]
    assert kinds == ["sensor.adapter", "sensor.lines", "sensor.lines", "sensor.zones", "sensor.lines"]


def test_the_queue_treats_lines_as_zones():
    core = CoreService()
    try:
        from signalweave_core.service import _touched, _what_is_left
        lines, both = {"lines": {"cam": [GATE]}}, {"lines": {"cam": [GATE], "b": []}, "zones": {"cam": [YARD]}}
        assert _touched(both) == {("lines", "cam"), ("lines", "b"), ("zones", "cam")}
        assert _touched({"options": {"cam": "x"}}) == {("options", "cam"), ("zones", "cam"), ("lines", "cam")}
        left = _what_is_left({**both, "zones_for": {"cam": "x", "b": "y"}}, {("zones", "cam")}, {"b"})
        assert left == {"lines": {"cam": [GATE]}, "zones_for": {"cam": "x"}}
        seq = core.queue_command("n", lines, at(0), "a", previous={"lines": {"cam": []}})
        assert core.pending_touches("n", {"lines": {"cam": []}})
        assert not core.pending_touches("n", {"zones": {"cam": 1}})
        assert core.commanded_settings("n")["lines"] == {"cam": [GATE]}
        (detail,) = core.db.execute("SELECT detail FROM audit WHERE kind='node.command.queued'").fetchone()
        assert json.loads(detail)["lines"] == {"cam": ["Gate"]}
        core.db.execute("UPDATE node_commands SET state='applied'")
        core.db.commit()
        assert core.revert_blocker("n", seq) is None
        back = core.revert_command("n", seq, at(0.1), "a")
        assert json.loads(core.db.execute("SELECT settings FROM node_commands WHERE seq=?", (back,)).fetchone()[0]) == {
            "lines": {"cam": []}}
    finally:
        core.close()


# -- the whole way -----------------------------------------------------------------------------------------------------
def test_from_made_up_detections_to_the_summary():
    rig, core = Rig(lines=[GATE], node="n1"), CoreService(node_rate=0)
    try:
        events = rig.tick() + rig.walk() + rig.over() + rig.walk(0.85, 0.4) + rig.over() + rig.walk(kind="vehicle")
        events += rig.over()
        now = T0 + timedelta(hours=12, seconds=rig.clock)
        for e in events:
            assert core.ingest(json.dumps(e), now) == "accepted", e["event_type"]
        cameras.update(core, now + timedelta(minutes=3))
        a = arrivals(core, T0, now + timedelta(minutes=3), UTC, None)
        today = lines_json(a, UTC)["Gate"]["today"]
        assert {k: v or 0 for k, v in today.items()} == {"people_in": 1, "people_out": 1, "vehicles_in": 1,
                                                       "vehicles_out": 0, "animals_in": 0, "animals_out": 0}
        assert zone_counts(a.events) == {"Yard": 3}
    finally:
        core.close()


@pytest.mark.parametrize("day,hours,offset", [("2026-11-01", 25, 4), ("2026-03-08", 23, 5), ("2026-11-02", 24, 5)])
def test_today_at_a_line_is_the_whole_day_also_when_the_clocks_change(day, hours, offset):
    """In New York, at 23:30, asked for the last 24 hours. The same numbers as in the report."""
    new_york = ZoneInfo("America/New_York")
    begin = datetime.fromisoformat(day).replace(hour=offset, tzinfo=UTC)
    now = begin + timedelta(hours=hours) - timedelta(minutes=30)
    site = Site()
    try:
        site.beats(begin - 30 * H, now)
        t = begin - 30 * H
        while t < now:
            describe(site, t, "Porch", lines=["Gate"])
            t += H
        cross(site, begin - timedelta(minutes=10))  # the day before
        cross(site, begin + timedelta(minutes=10))
        cross(site, now - timedelta(minutes=10))
        site.look(now)
        zones = (("n1", "porch", "Porch"), ("n1", "porch", "Gate"))
        for viewer in (None, zones):
            seen = arrivals(site.core, now - 24 * H, now, new_york, False, viewer)
            today = lines_json(seen, new_york, site.core)["Gate"]
            date_ = begin.astimezone(new_york).date()
            rows = totals(site.core, periods(date_, date_ + timedelta(days=1), "day", now, new_york), now, new_york,
                          False, viewer)
            row, = (r for r in rows if r["area"] == "line")
            assert today["today"]["people_in"] == row["people_in"] == 2
            if viewer is None:
                assert today["watched_today"]["length_s"] == row["length_s"] == hours * 3600 - 1800
                assert today["watched_today"]["watched_s"] == row["watched_s"]
    finally:
        site.core.close()


def test_the_view_of_a_line_is_told_to_a_viewer_by_the_hour(site):
    """Its end tells to the second when a light was switched on (ADR-0035)."""
    site.beats(0, 24)
    for hour in range(24):
        describe(site, hour, "Porch", lines=["Gate"])
    site.beats(0, 24, sensor="back")
    for hour in range(24):
        describe(site, hour, "Yard", sensor="back")
    for when, view, for_s in ((10.4, "dark", 360), (11.2, "ok", 0)):
        site.put("sensor.view", when, {"view": view, "for_s": for_s})
    site.put("sensor.view", 15.2, {"view": "dark", "for_s": 0}, sensor="back")
    site.put("sensor.view", 15.7, {"view": "ok", "for_s": 0}, sensor="back")
    site.look(24)
    shown = (("n1", "porch", "Porch"), ("n1", "porch", "Gate"), ("n1", "back", "Yard"))

    def told_of(since, until, **asked):
        return [(n.start, n.end, n.what, n.sensors) for n in site.ask(since, until, 24, **asked).about_line("Gate")[2]]
    porch = (("n1", "porch"),)
    assert told_of(0, 24) == [(at(10.3), at(11.2), "dark", porch)]
    assert told_of(0, 24, viewer_zones=shown) == [(at(10), at(12), "dark", porch)]
    # nor by asking for one minute after the other: also where the period does not touch the time itself
    assert told_of(11.5, 11.9, viewer_zones=shown) == [(at(11.5), at(11.9), "dark", porch)]
    assert told_of(10, 10.1, viewer_zones=shown) == [(at(10), at(10.1), "dark", porch)]
    assert told_of(11.5, 11.9) == [] and told_of(12, 24, viewer_zones=shown) == []


def test_the_passages_by_week_are_unknown_where_nobody_watched_and_never_0(site):
    site.beats(0, 30)
    for hour in (0, 10, 20, 30):
        describe(site, hour, "Porch", lines=["Gate"])
    cross(site, 5)
    cross(site, 26, "out", "vehicle")
    site.look(31)
    a = arrivals(site.core, at(0), at(24 * 15), UTC, False)
    gate = lines_json(a, UTC)["Gate"]
    weeks = list(coverage_json(a, UTC)["weeks"])
    assert weeks == ["2026-W49", "2026-W50", "2026-W51"] == list(gate["by_week"]) == list(gate["watched_by_week"])
    assert (gate["by_week"]["2026-W49"]["people_in"], gate["by_week"]["2026-W49"]["vehicles_out"],
            gate["by_week"]["2026-W49"]["people_out"]) == (1, 1, 0)
    assert set(gate["by_week"]["2026-W50"].values()) == {None} and gate["watched_by_week"]["2026-W50"]["some_s"] == 0
    viewer = arrivals(site.core, at(0), at(24 * 15), UTC, False, viewer_zones=(("n1", "porch", "Gate"),))
    assert "watched_by_week" not in lines_json(viewer, UTC)["Gate"]
    assert lines_json(viewer, UTC)["Gate"]["by_week"]["2026-W49"]["people_in"] == 1



@pytest.mark.parametrize("types, zone, reason", [
    (EVERYTHING, "Gate", "line_not_reported"), (("vision.",), "Gate", "line_not_reported"),
    (EVERYTHING, "Porch", "zone_not_reported")])
def test_a_filter_by_a_name_alone_says_whether_a_line_or_a_zone_was_not_reported(site, types, zone, reason):
    site.beats(0, 12)
    for hour in range(13):
        describe(site, hour, "Porch" if hour < 8 else "Yard", lines=["Gate"] if hour < 8 else [])
    site.look(12)
    assert told(site.ask(0, 12, types=types, zone=zone).site) == [(0, 7, "watched"), (7, 12, reason)]
