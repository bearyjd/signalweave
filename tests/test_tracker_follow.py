"""A track goes on where its own speed takes it (ADR-0036). Made-up tracks only: nothing here says how well a real
camera counts. The whole comparison is `scripts/tracker_cases.py`; a small part of it runs here."""
import importlib.util
import math
import random
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("cv2")

from coverage_site import Site
from signalweave_adapter_vision import tracker
from signalweave_adapter_vision.camera import CameraAdapter
from signalweave_adapter_vision.detector import Detection
from signalweave_adapter_vision.tracker import Tracker, iou
from signalweave_adapter_vision.zones import parse_zones
from signalweave_core.service import CoreService
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool
from signalweave_sdk import Reason

spec = importlib.util.spec_from_file_location(
    "tracker_cases", Path(__file__).resolve().parent.parent / "scripts/tracker_cases.py")
tc = importlib.util.module_from_spec(spec)
sys.modules["tracker_cases"] = tc
spec.loader.exec_module(tc)

ZONE = {"name": "frame", "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]]}
HALVES = [{"name": n, "polygon": [[a, 0], [b, 0], [b, 1], [a, 1]]} for n, a, b in (("l", 0, 0.5), ("r", 0.5, 1))]


def at(s):
    return tc.T0 + timedelta(seconds=s)


def person(x, y=0.9, kind="person", w=0.1):
    return Detection(kind, (x, y - 0.4, x + w, y), 0.9)


def follow(*seen):
    """A tracker that saw one person at each (time, x)."""
    tr = Tracker(parse_zones([ZONE]))
    for t, x in seen:
        tr.update([person(x)], at(t))
    return tr


WALK = [(i / 8, 0.1 + 0.05 * i) for i in range(5)]  # 0.4 of the picture a second; last seen at 0.5 s and x = 0.3


def goes_on(tr, t, x, step=0.05, pictures=4, **kw):
    """Somebody is seen from `t` on at `x`, and moves on by `step` a picture."""
    out = []
    for i in range(pictures):
        out += tr.update([person(x + step * i, **kw)], at(t + i / 8))
    return out


def test_one_missed_picture_does_not_lose_somebody_who_walks_sideways():
    tr = follow(*WALK)
    first = tr.tracks[0]
    tr.update([], at(0.625))
    tr.update([person(0.4)], at(0.75))  # a whole box further on: nothing overlaps the last box
    assert len(tr.tracks) == 2 and tr.tracks[1].after is first  # perhaps the same one: the next picture tells
    tr.update([person(0.45)], at(0.875))
    assert tr.tracks == [first] and (first.hits, first.box[0], first.last_seen) == (7, 0.45, at(0.875))


@pytest.mark.parametrize("later, x, step, same", [
    (1.0, 0.7, 0.05, True), (1.5, 0.7, 0.05, True),  # moved on by one second's walk, and not by more
    (1.5, 0.78, 0.05, False), (1.51, 0.7, 0.05, False),  # nobody is looked for there after a second and a half
    (1.51, 0.3, 0, True), (4.9, 0.3, 0, True),  # the last box counts for five seconds, as before
])
def test_how_far_and_how_long_it_looks_ahead(later, x, step, same):
    tr = follow(*WALK)
    goes_on(tr, 0.5 + later, x, step, pictures=4 if step else 10)
    assert (len(tr.tracks) == 1) is same


def test_the_overlap_that_is_needed_is_the_same_ahead_as_at_the_last_box():
    for x, same in ((0.7 + 0.0665, True), (0.7 + 0.0667, False)):  # two thirds of the width: an overlap of 0.2
        tr = follow(*WALK)
        goes_on(tr, 1.5, x)
        assert (len(tr.tracks) == 1) is same, x


@pytest.mark.parametrize("step, same", [(0.05, True), (0.026, True), (0.024, False), (0, False), (-0.006, False)])
def test_somebody_new_where_the_one_who_left_would_be_by_now_is_not_that_one(step, same):
    """At least half as fast, the same way."""
    tr = follow(*WALK)
    tr.update([], at(0.625))
    goes_on(tr, 0.75, 0.4, step, pictures=2)
    assert (len(tr.tracks) == 1) is same and all(t.after is None for t in tr.tracks)


def visits(tr, boxes, kind="person"):
    out = []
    for i, box in enumerate(boxes):
        out += tr.update([Detection(kind, (box[0], 0.5, box[1], 0.9), 0.9)] if box else [], at(i / 8))
    out += tr.update([], at(len(boxes) / 8 + 20))
    return [(m.action, m.zone, m.track.track_id, m.dwell_s) for m in out]


def test_who_comes_just_ahead_of_one_who_left_has_a_visit_of_his_own():
    boxes = [(0.1 + 0.04 * i, 0.2 + 0.04 * i) for i in range(17)] + [None] * 2
    boxes += [(0.86 - 0.006 * i, 0.96 - 0.006 * i) for i in range(17)]
    zones = [{"name": n, "polygon": [[a, 0], [b, 0], [b, 1], [a, 1]]} for n, a, b in (("l", 0, 0.8), ("r", 0.8, 1))]
    got = visits(Tracker(parse_zones(zones)), boxes)
    assert [(a, z, d) for a, z, _, d in got] == [
        ("entered", "l", None), ("entered", "r", None), ("exited", "l", 0.125), ("exited", "r", 0.125)]
    assert got[0][2] == got[2][2] != got[1][2] == got[3][2]


def test_a_box_that_only_grew_does_not_lead_to_the_next_movement():
    boxes = [(0.14, 0.24)] * 17 + [(0.14, 0.4)] + [None] * 2 + [(0.38, 0.48)] * 17
    got = visits(Tracker(parse_zones([ZONE])), boxes, "motion")
    assert [a for a, *_ in got] == ["entered", "entered", "exited", "exited"]


def test_a_guess_is_never_reported_and_is_given_up_after_a_second_and_a_half():
    tr = Tracker(parse_zones([ZONE]), hit_period_s=0)  # by pictures alone: three are enough
    for t, x in WALK:
        tr.update([person(x)], at(t))
    tr.update([], at(0.625))
    assert tr.update([person(0.4)], at(0.75)) == []
    guess = tr.tracks[1]
    assert tr.update([person(0.4)], at(0.76)) == tr.update([person(0.4)], at(0.77)) == []
    assert tr.update([], at(2.25)) == [] and guess.after  # not yet: 1.5 s
    [entered] = tr.update([], at(2.26))
    assert guess.after is None and entered.track is guess and entered.at == at(0.77)  # with the time it had


def test_a_guess_is_too_late_after_a_second_and_a_half_also_if_it_is_in_the_right_place():
    pictures = [[0.1 + 0.01 * i] for i in range(17)] + [[]] * 7 + [[0.34]]
    tr, out = Tracker(parse_zones([ZONE])), []
    for i, xs in enumerate(pictures):
        out += tr.update([person(x - 0.05) for x in xs], at(i / 8))
    for i in range(1, 13):
        out += tr.update([], at(3 + i / 8))
    for i in range(21):
        out += tr.update([person(0.405 - 0.05)], at(4.6 + i / 8))
    out += tr.update([], at(20))
    assert [m.action for m in out] == ["entered", "entered", "exited", "exited"]
    assert out[0].track is out[2].track is not out[1].track and out[2].dwell_s == 0.125


@pytest.mark.parametrize("period", [0, 0.5, 1])
def test_who_stayed_behind_tells_nothing_until_he_is_known_to_be_the_older_one(period):
    pictures = [*steps(0.1, 0.025, 17), *[[]] * 3, [0.6], *[[0.5]] * 19]
    said, tracks = told(pictures, hit_period_s=period)
    assert [a for a, *_ in said] == ["entered", "exited"] and tracks == 1 and said[1][2] == 4.875


@pytest.mark.parametrize("period", [0, 0.5, 1])
def test_every_entry_has_one_exit_of_the_same_track(period):
    """Whatever is seen, as long as the clock runs on. And a track is told of only in the order of time."""
    guesses = 0
    for seed in range(100):
        r = random.Random(f"{period}/{seed}")
        fps, zones = r.choice((1, 2, 5, 8, 15, 30)), [ZONE] if seed % 2 else HALVES
        tr, inside, last = Tracker(parse_zones(zones), hit_period_s=period), {}, {}
        movers = [(r.uniform(0, 5), r.uniform(0, 0.9), r.choice((0, 0, 0.1, 0.3, 0.6)), r.choice((-1, 1)))
                  for _ in range(r.randint(1, 5))]
        lost, t = r.choice((0, 0.1, 0.4)), 0.0
        for i in range(12 * fps + 2):
            t += r.uniform(0.7, 1.3) / fps if i < 12 * fps else 30
            seen = [person(x + way * speed * (t - start) % 0.9 + r.gauss(0, 0.005)) for start, x, speed, way in movers
                    if start <= t < start + 6 and r.random() > lost]
            if r.random() < 0.1:
                seen.append(person(r.uniform(0, 0.9)))
            told_now = tr.update(seen if i < 12 * fps else [], at(t))
            guesses += sum(x.after is not None for x in tr.tracks)
            for m in told_now:
                key = m.track.track_id
                assert m.at >= last.get(key, m.at) and m.at <= at(t), seed
                last[key] = m.at
                if m.action == "entered":
                    assert key not in inside, seed
                    inside[key] = m.zone, m.at
                else:
                    zone, since = inside.pop(key)
                    assert zone == m.zone and m.dwell_s == (m.at - since).total_seconds() >= 0, seed
        assert not inside and not tr.tracks, seed
    assert guesses > 200


# Zones: name, x and y from and to. Then where the feet are: x, and the lower edge of the box (1: cut off).
LEFT = [("private", 0, 0.5, 0, 1), ("frame", 0, 1, 0, 1)]
SHORT = [("private", 0, 1, 0.4, 0.979), ("frame", 0, 1, 0, 1)]
STRIP = [("strip", 0, 1, 0.99, 1), ("private", 0, 1, 0.4, 0.99)]
THIN = [("private", 0, 0.5, 0.99, 1), ("frame", 0, 1, 0, 1)]
LOW = [
    (LEFT, [(0.45, 1)] * 3 + [(0.55, 1)] * 2 + [(0.55, 0.98)] + [(0.45, 1)] * 6),
    (LEFT, [(0.52, 1)] * 4 + [(0.52, 0.98)] * 2 + [(0.48, 0.98)] + [(0.45, 1)] * 3),
    (LEFT, [(0.51, 1)] * 4 + [(0.51, 0.98)] * 3 + [(0.45, 1)] * 5),
    (SHORT, [(0.5, 0.975)] * 2 + [(0.5, 1)] * 8),
    (SHORT, [(0.5, 1)] * 2 + [(0.5, 0.975)] + [(0.5, 1)] * 8),
    (STRIP, [(0.5, 0.989)] * 4 + [(0.5, 1)] * 4 + [(0.5, 0.989)] * 4),
    (STRIP, [(0.5, 1)] * 4 + [(0.5, 0.98)] * 3 + [(0.5, 1)] * 4),
    (STRIP, [(0.5, y) for y in (1, 0.985, 0.985, 0.985, 1, 1, 1, 1)]),
    (THIN, [(0.51, 1)] * 4 + [(0.4, 1)] * 7),
    (THIN, [(0.4, 0.95)] * 4 + [(0.4, 1)] * 7),
]


def feet(x, low):
    return Detection("person", (x - 0.1, 0.3, x + 0.1, low), 0.9)


def one_track(zones, pictures, joins, period, step):
    """What is told of one person, and what the track knows in the end. `joins`: {picture from which on the sightings
    are only perhaps his: number of pictures until it is known that they are}. None: all of one track at once."""
    class Joined(Tracker):
        def _pairs(self, detections, now):
            if not self.tracks or not detections:
                return []
            guess = "still" if len(self.tracks) == 1 and i in joins else ""
            return [(len(self.tracks) - 1, 0, guess)]

    until = 0
    tr = Joined(parse_zones([{"name": n, "polygon": [[a, c], [b, c], [b, d], [a, d]]} for n, a, b, c, d in zones]),
                hit_period_s=period, max_age_s=1000)
    out = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tracker.Track, "goes_on", lambda t, now: True if i >= until else None)
        for i, place in enumerate(pictures):
            if i in joins and len(tr.tracks) == 1 and place:
                until = i + joins[i]
            out += tr.update([feet(*place)] if place else [], at(i * step))
        for i in range(len(pictures), len(pictures) + 12):  # known by now, whatever was asked for
            out += tr.update([], at(i * step))
    [t] = tr.tracks
    assert t.seen is None
    return [(m.action, m.zone, m.at, m.dwell_s, m.direction, m.view) for m in out], (
        t.zone, t.entered, t.guessed, t.unsure, t.seen_in, t.sure_zone, t.sure_hits, t.sure_since, t.candidate,
        t.candidate_hits, t.candidate_since, t.confirmed, t.hits, t.first_seen, t.box, t.origin)


@pytest.mark.parametrize("zones, path", LOW)
def test_the_rules_for_feet_below_the_picture_hold_across_a_join(zones, path):
    """With a gap and a join at every place, it comes out as if it had been one track from the start."""
    for gap in (0, 1, 3):
        for k in range(1, len(path)):
            pictures = path[:k] + [None] * gap + path[k:]
            whole = one_track(zones, pictures, {}, 1, 1)
            for long in range(1, 6):
                assert one_track(zones, pictures, {k + gap: long}, 1, 1) == whole, (gap, k, long)


def test_random_walks_at_the_lower_edge_come_out_the_same_with_joins_and_without():
    told_of = 0
    for seed in range(400):
        r = random.Random(seed)
        zones = [*r.sample([("private", 0, 0.5, 0, 1), ("private", 0, 1, 0.4, r.choice((0.979, 0.985, 0.99))),
                            ("strip", 0, 1, 0.99, 1), ("low", 0.3, 0.7, 0.9, 0.995)], r.randint(1, 3)),
                 ("frame", 0, 1, 0, 1)]
        x, low, pictures = r.uniform(0.3, 0.7), 1.0, []
        for _ in range(60):
            x = min(0.9, max(0.1, x + r.gauss(0, 0.02)))
            low = r.choice((low, low, low, 1, 1, 0.995, 0.985, 0.975, 0.95))
            pictures.append((x, low) if r.random() > 0.2 else None)
        joins = {i: r.randint(1, 8) for i in range(1, 60) if r.random() < 0.2}
        period = r.choice((0, 0.5, 1))
        whole = one_track(zones, pictures, {}, period, 0.125)
        assert one_track(zones, pictures, joins, period, 0.125) == whole, seed
        told_of += len(whole[0])
    assert told_of > 400


@pytest.mark.parametrize("later", [
    [0.44] * 24,  # stops out of sight
    [0.44 + 0.02 * i for i in range(12)],  # goes on where he was last
])
def test_who_was_seen_in_a_private_zone_is_not_told_in_the_frame_after_a_gap(later):
    """The feet were seen in the private zone; then he is gone, found again as a guess, and cut off by the edge."""
    zones = [{"name": n, "polygon": [[0, a], [1, a], [1, b], [0, b]]}
             for n, a, b in (("private", 0.4, 0.979), ("frame", 0, 1))]
    tr, out = Tracker(parse_zones(zones)), []
    for i in range(13):
        out += tr.update([feet(0.2 + 0.02 * i, 0.975)], at(i / 8))
    for i in range(13, 20):
        out += tr.update([], at(i / 8))
    for i, x in enumerate(later):
        out += tr.update([feet(x, 1)], at((20 + i) / 8))
        assert i or tr.tracks[1].after
    assert len(tr.tracks) == 1
    out += tr.update([], at(30))
    assert "frame" not in [m.zone for m in out]


def private_then_frame(*later):
    """The feet are seen in a protected zone for 3 s; 0.9 s later somebody is there again, the feet cut off."""
    zones = [{"name": n, "polygon": [[0, a], [1, a], [1, b], [0, b]]}
             for n, a, b in (("private", 0.4, 0.97), ("frame", 0, 1))]
    tr, out = Tracker(parse_zones(zones)), []
    for i in range(23):
        out += tr.update([feet(0.2 + 0.015 * i, 0.96)], at(i / 7.5))
    x, separate = 0.2 + 0.015 * 22, False
    for i in range(23, 29):
        out += tr.update([], at(i / 7.5))
    for i, (left, right) in enumerate(later):
        box = (x - 0.1 + left, 0.3, x + 0.1 + right, 1)
        out += tr.update([Detection("person", box, 0.9)], at((29 + i) / 7.5))
        separate |= len(tr.tracks) == 2 and not tr.tracks[1].after
    out += tr.update([], at(60))
    return {m.zone for m in out}, separate


@pytest.mark.parametrize("later", [
    [(0, 0)] * 2 + [(-0.12, 0)] * 28,  # stands, and the box grows on one side
    [(0, 0)] * 2 + [(-0.06, -0.06)] * 28,  # steps back once
    [(-0.015 * i, -0.015 * i) for i in range(20)],  # turns back
])
def test_who_is_judged_to_be_another_is_not_guessed_out_of_the_zone_the_first_was_seen_in(later):
    assert private_then_frame(*later) == ({"private"}, True)


def test_a_guess_knows_the_zones_of_both_until_it_is_settled():
    tr = Tracker(parse_zones(HALVES))
    for i in range(17):
        tr.update([person(0.02 + 0.025 * i)], at(i / 8))
    for i in range(17, 24):
        tr.update([], at(i / 8))
    tr.update([person(0.44)], at(3))
    [first, guess] = tr.tracks
    assert guess.after is first and guess.seen_in == {"l"}
    tr.update([person(0.46)], at(3.125))  # in the right half now, still not known
    assert guess.after and guess.seen_in == {"l", "r"} and first.seen_in == {"l"}


def test_a_box_without_area_is_no_sighting():
    tr = Tracker(parse_zones([ZONE]))
    for i in range(24):
        flat = [Detection("person", box, 0.9) for box in ((0.3, 1.0, 0.4, 1.0), (0.3, 0.2, 0.3, 0.6))]
        out = tr.update([*flat, person(0.6)] if i < 23 else [], at(i / 8 if i < 23 else 20))
        assert len(tr.tracks) == (i < 23)
    assert [m.action for m in out] == ["exited"] and not tr.tracks
    assert tracker.Track("person", (0.3, 1.0, 0.4, 1.0), at(0), at(0)).brisk() is False


def test_the_detector_leaves_out_what_begins_at_the_edge():
    from signalweave_adapter_vision.detector import YoloxDetector

    detector = YoloxDetector.__new__(YoloxDetector)
    detector._size, detector._name, detector.threshold, detector.nms = (32, 32), "in", 0.3, 0.45
    raw = np.zeros((21, 85), np.float32)  # 16 places of 8 pixels, then 4 of 16 and one of 32
    raw[:, 2:4] = -10
    for k, (y, high) in {0: (8.0, 0.0), 2: (1.0, 0.0)}.items():  # centres 64 and 8 pixels down, 8 pixels high
        raw[k, 1], raw[k, 2:4], raw[k, 4], raw[k, 5] = y, high, 1, 0.9
    detector._session = type("Session", (), {"run": lambda self, *_: [raw[None]]})()
    [found] = detector.detect(np.zeros((32, 32, 3), np.uint8))
    assert found.kind == "person" and found.box[3] > found.box[1]


def test_a_fault_in_one_track_ends_the_visits_and_not_the_counting(monkeypatch, caplog):
    tr = Tracker(parse_zones([ZONE]))
    entered = [m for i in range(17) for m in tr.update([person(0.2), person(0.6)], at(i / 8))]
    bad = tr.tracks[0]
    whole = tracker.Track.see

    def see(self, d, now):
        if self is bad:
            raise ZeroDivisionError("secret")
        whole(self, d, now)
    monkeypatch.setattr(tracker.Track, "see", see)
    out = tr.update([person(0.2), person(0.6)], at(17 / 8))
    assert {(m.action, m.track.track_id, m.at, m.dwell_s) for m in out} == {
        ("exited", m.track.track_id, at(2), 0.125) for m in entered}
    assert "ZeroDivisionError" in caplog.text and "secret" not in caplog.text
    out = [m for i in range(18, 36) for m in tr.update([person(0.2), person(0.6)], at(i / 8))]
    assert [m.action for m in out] == ["entered"] * 2

    def fails(*_):
        raise ValueError
    monkeypatch.setattr(tr, "_settle", fails)
    assert [m.action for m in tr.settle()] == ["exited"] * 2 and not tr.tracks


def test_a_lasting_fault_reaches_the_health_of_the_sensor_and_is_logged_seldom(monkeypatch, caplog):
    clock = [1000.0]
    monkeypatch.setattr(tracker, "time", type("T", (), {"monotonic": lambda: clock[0]}))
    tr = Tracker(parse_zones([ZONE]))
    whole, bad = tr._pairs, []

    def pairs(*a):
        if bad:
            raise ZeroDivisionError("secret")
        return whole(*a)
    monkeypatch.setattr(tr, "_pairs", pairs)
    for i in range(17):
        tr.update([person(0.2)], at(i / 8))
    bad.append(1)
    assert [m.action for m in tr.update([person(0.2)], at(3))] == ["exited"] and tr.update([], at(4)) == []
    bad.clear()
    assert tr.update([person(0.2)], at(5)) == []  # a good one between: it counts from the start again
    bad.append(1)
    assert tr.update([], at(6)) == tr.update([], at(7)) == []
    bad.clear()
    assert tr.update([], at(7.5)) == tr.settle() == []  # nobody to see: that proves nothing
    bad.append(1)
    for i in range(3):
        with pytest.raises(RuntimeError) as e:
            tr.update([], at(8 + i))
        assert isinstance(e.value.args[0], Reason) and "ZeroDivisionError" in str(e.value)
        assert "secret" not in str(e.value) and e.value.__suppress_context__
    assert tr.settle() == [] and caplog.text.count("starts again") == 1
    for seconds, lines in ((1599.9, 1), (1600, 2)):
        clock[0] = seconds
        with pytest.raises(RuntimeError):
            tr.update([], at(20))
        assert caplog.text.count("starts again") == lines
    bad.clear()
    assert tr.update([person(0.2)], at(21)) == [] and tr.tracks
    monkeypatch.setattr(tr, "_settle", None)
    assert [tr.settle() for _ in range(4)] == [[]] * 4  # the zones still change and the camera still stops


def test_a_camera_that_is_switched_on_again_starts_without_the_old_faults(monkeypatch):
    camera = CameraAdapter("cam", "n", {"source": "x", "zones": [ZONE]}, detector=Given())
    monkeypatch.setattr(camera.tracker, "_pairs", None)
    for i in range(6):  # the third in a row would raise
        camera.stop() if i % 2 == 0 else None
        camera._process(np.zeros((24, 32, 3), np.uint8), at(i))
    with pytest.raises(RuntimeError):
        camera._process(np.zeros((24, 32, 3), np.uint8), at(6))


def test_a_camera_whose_tracker_always_fails_is_not_healthy(monkeypatch):
    camera = CameraAdapter("cam", "n", {"source": "x", "zones": [ZONE]}, detector=Given())
    node = EdgeNode("n", [camera], PrivacyFilter(PrivacyPolicy(), "n"), Spool(), MemoryTransport())
    monkeypatch.setattr(camera.tracker, "_pairs", None)
    monkeypatch.setattr(camera, "_advance", lambda now: camera._process(np.zeros((24, 32, 3), np.uint8), now))
    states = []
    for i in range(9):
        node.tick(at(i))
        states.append(camera.health.state)
    assert states[1:] == ["running"] + ["degraded"] * 4 + ["failed"] * 3
    assert camera.health.last_error == "RuntimeError: the tracker fails again and again (TypeError)"


@pytest.mark.parametrize("left", [None, 5, ["entered"], RuntimeError()])
def test_a_sensor_is_switched_off_whatever_it_has_left_to_tell(left, caplog):
    def last_events():
        if isinstance(left, Exception):
            raise left
        return left

    camera = CameraAdapter("cam", "n", {"source": "x"}, detector=Given())
    camera.last_events = last_events
    node = EdgeNode("n", [camera], PrivacyFilter(PrivacyPolicy(), "n"), Spool(), MemoryTransport())
    assert [e.event_type for e in node._set_enabled(camera, False, at(0))] == ["sensor.health"]
    assert camera.sensor_id in node.disabled and "did not stop cleanly" in caplog.text


class Given:
    """Finds what it is told to."""
    boxes: list = []

    def detect(self, frame):
        return self.boxes


def watch(camera, pictures, start=0.0):
    for i, x in enumerate(pictures):
        camera._detector.boxes = [] if x is None else [person(x)]
        camera._process(np.zeros((24, 32, 3), np.uint8), at(start + i / 8))


UNSETTLED = [0.1 + 0.025 * i for i in range(9)] + [None] * 7 + [0.3] * 5  # seen 1 s, gone 0.9 s, seen again for 0.5 s


def test_who_is_held_back_when_the_camera_is_switched_off_is_told_once():
    camera = CameraAdapter("cam", "n", {"source": "x", "hit_period_s": 1, "zones": [ZONE]}, detector=Given())
    node = EdgeNode("n", [camera], PrivacyFilter(PrivacyPolicy(), "n"), Spool(), MemoryTransport())
    watch(camera, UNSETTLED)
    assert camera.tracker.tracks[1].after and not camera._collect()
    told = node._set_enabled(camera, False, at(3))
    assert [(e.event_type, e.zone) for e in told] == [("vision.person.entered", "frame"), ("sensor.health", None)]
    assert datetime.fromisoformat(told[0].timestamp) == at(2)
    assert not camera.last_events() and not camera._collect() and len(camera.tracker.tracks) == 1
    # a camera without a guess has nothing more to say, and what was only queued is dropped as before
    watch(camera, [0.3] * 3, start=2.625)
    camera._events.append("queued")
    camera.stop()
    assert not camera.last_events() and not camera._collect()


def test_what_was_seen_before_the_zones_changed_belongs_to_the_old_ones():
    def zone(name):
        return {**ZONE, "name": name}

    camera = CameraAdapter("cam", "n", {"source": "x", "hit_period_s": 1, "zones": [zone("old")]}, detector=Given())
    watch(camera, UNSETTLED)
    camera.apply_remote("zones", [zone("new")])
    watch(camera, [0.3] * 24, start=2.625)
    told = [(e.event_type.split(".")[-1], e.zone, datetime.fromisoformat(e.timestamp)) for e in camera._collect()]
    assert [(a, z) for a, z, _ in told] == [("entered", "old"), ("exited", "old"), ("entered", "new")]
    assert told[0][2] == at(2) and told[1][2] == told[2][2] >= at(2.625)


def test_every_guess_ends_when_it_must():
    """One that was found where the last box was is the older one, one ahead of it is not."""
    tr = follow(*WALK)
    tr.update([], at(0.625))
    tr.update([person(0.4)], at(0.75))
    assert tr.settle() == [] and len(tr.tracks) == 2 and all(t.seen is None for t in tr.tracks)
    assert tr.tracks[1].hits == 1 and tr.settle() == []


def test_the_script_takes_whole_numbers_and_others_for_the_same():
    assert tc.run(Tracker, "crowd", 3, 8, "hard") == tc.run(Tracker, "crowd", 3, 8.0, "hard")


def test_an_event_shows_what_the_track_looked_like_then():
    """The first box in the middle of the way, the later ones bigger, surer and of another colour."""
    camera = CameraAdapter("cam", "node", {"source": "x"})
    for kind in ("motion", "vehicle"):
        tr = Tracker(parse_zones([ZONE]))
        for i in range(13):
            tr.update([Detection(kind, (0.15 + 0.02 * i, 0.4, 0.25 + 0.02 * i, 0.9), 0.5, "car", "red")], at(i / 8))
        out = []
        for i in range(20, 29):
            late = i > 20
            box = (0.39, 0.1 if late else 0.4, 0.49, 0.9)
            out += tr.update([Detection(kind, box, 0.9 if late else 0.6, "van" if late else "car",
                                        "blue" if late else "red")], at(i / 8))
        [entered] = out
        event = camera._event(entered)
        assert entered.at == at(2.5) and event.confidence == 0.6
        assert event.metadata["area_fraction"] == 0.05 if kind == "motion" else (
            (event.metadata["category"], event.metadata["color"]) == ("car", "red"))


def test_a_guess_is_judged_after_a_quarter_of_a_box_and_by_half_of_the_way():
    def judge(seconds, gone):
        old, box = tracker.Track("person", (0, 0, 0.5, 0.5), at(0), at(0), speed=(0.5, 0)), (0.0, 0.0, 0.5, 0.5)
        t = tracker.Track("person", (gone, 0, 0.5 + gone, 0.5), at(1), at(1), after=old,
                          seen=[(Detection("person", box, 0.9), at(1))])
        return t.goes_on(at(1 + seconds))

    assert [judge(0.125, 0.0625), judge(0.249, 0.12), judge(0.25, 0.0625), judge(0.25, 0.061)] == [
        None, None, True, False]


def told(centres, zones=(ZONE,), **kw):
    """What is reported of these pictures at 8 a second (the middles of all boxes, 0.1 wide) and of 8 s without any."""
    tr, out = Tracker(parse_zones(list(zones)), **kw), []
    for i, xs in enumerate([*centres, *[[]] * 64]):
        out += tr.update([person(x - 0.05) for x in xs], at(i / 8))
    said = [(m.action, m.zone, (m.at - at(0)).total_seconds(), m.dwell_s) for m in out]
    return said, len({m.track.track_id for m in out})


def steps(start, step, n):
    return [[start + step * i] for i in range(n)]


def test_who_walks_back_over_the_place_of_a_lost_track_keeps_his_own():
    """The older track is not seen any more, but its last box fits best there."""
    tr = follow(*[(i / 8, 0.1 + 0.05 * i) for i in range(9)])  # to 0.5
    lost = tr.tracks[0]
    for i in range(9, 22):
        tr.update([person(0.8)] if i > 20 else [], at(i / 8))  # too far off: a track of its own
    walker = tr.tracks[1]
    for i, x in enumerate((0.75, 0.7, 0.65, 0.6, 0.55, 0.5, 0.45, 0.4)):
        tr.update([person(x + 0.004 * (i % 2))], at((22 + i) / 8))
        assert tr.tracks == [lost, walker] and walker.last_seen == at((22 + i) / 8), x


def test_a_false_box_ahead_does_not_take_the_track_of_who_stays_behind():
    walk = [[0.1]] * 8 + steps(0.1, 0.05, 9)
    one = [("entered", "frame", 1.875, None), ("exited", "frame", 4.25, 2.375)], 1
    assert told([*walk, [0.49, 0.55], *[[0.49]] * 17]) == one
    assert told([*walk, [0.6], *[[0.49]] * 17]) == one  # he was missed in the picture with the false box


def test_who_stays_behind_is_somebody_new_if_the_one_ahead_goes_on():
    """One was hidden by the other."""
    tr = follow(*[(i / 8, 0.05 * i) for i in range(9)])  # to 0.4
    first = tr.tracks[0]
    tr.update([person(0.45), person(0.41)], at(9 / 8))
    assert len(tr.tracks) == 3 and tr.tracks[1].after is first
    tr.update([person(0.5), person(0.41)], at(10 / 8))
    assert first.box[0] == 0.5 and len(tr.tracks) == 2 and tr.tracks[1].hits == 2 and not tr.tracks[1].seen


def test_every_sighting_is_looked_at_once_when_a_guess_is_settled():
    for later, x in (([0.45, 0.3], 0.3), ([0.4], 0.4)):  # somebody new just when it is known; and nobody the same
        tr = follow(*WALK)
        tr.zones = parse_zones([ZONE])
        tr.update([], at(0.625))
        tr.update([person(0.4)], at(0.75))
        tr.update([person(v) for v in later], at(0.875))
        [t] = [t for t in tr.tracks if t.box[0] == x]
        assert t.seen is None and t.sure_hits == t.candidate_hits == t.hits == (1 if x == 0.3 else 2)


def test_a_guess_that_is_not_seen_ends_with_the_time_that_a_track_is_kept():
    tr = Tracker([], max_age_s=0.5)
    for t, x in WALK:
        tr.update([person(x)], at(t))
    tr.update([], at(0.625))
    tr.update([person(0.4)], at(0.75))
    tr.update([], at(1.25))
    assert len(tr.tracks) == 2 and tr.tracks[1].after
    tr.update([], at(1.26))
    assert tr.tracks == []


def test_who_stayed_behind_is_the_nearest_and_only_if_near_enough():
    def after_a_false_box(*xs, **kw):
        """He was last seen at 0 to 0.25; a false box is where he should be next, and then others are found."""
        tr = Tracker([], **kw)
        for i in range(5):
            tr.update([Detection("person", (0.125 * i - 0.5, 0, 0.125 * i - 0.25, 1), 0.9)], at(i / 8))
        tr.update([], at(0.625))
        tr.update([Detection("person", (0.25, 0, 0.5, 1), 0.9)], at(0.75))
        tr.update([Detection("person", (x, 0, x + 0.25, 1), 0.9) for x in xs], at(0.875))
        return tr.tracks[1].stayed

    assert after_a_false_box(0.0625, 0.03125, -0.09375).box[0] == 0.03125
    assert after_a_false_box(-0.166).box[0] == -0.166 and after_a_false_box(-0.1675) is None  # two thirds of the width
    assert after_a_false_box(-0.125, min_iou=1 / 3) and after_a_false_box(-0.126, min_iou=1 / 3) is None


def test_two_boxes_that_fit_the_last_place_equally_well_are_no_reason_to_guess():
    tr = Tracker([])
    for i in range(5):
        tr.update([Detection("person", (0.125 * i, 0, 0.125 * i + 0.25, 1), 0.9)], at(i / 8))
    tr.update([Detection("person", (x, 0, x + 0.25, 1), 0.9) for x in (0.375, 0.625)], at(0.625))
    assert len(tr.tracks) == 2 and all(t.after is None for t in tr.tracks)


def test_the_pace_follows_slowly_and_in_both_directions():
    def pace(*seen):
        t = tracker.Track("person", (0, 0, 0.5, 0.5), at(0), at(0))
        for s, x, y in seen:
            t.see(Detection("person", (x, y, x + 0.5, y + 0.5), 0.9), at(s))
        return t.pace

    assert pace((0.5, 0.25, -0.125)) == (0.125, -0.0625) and pace((2, 0.5, 1)) == (0.25, 0.5)
    assert pace((4, 1, 2)) == (0.25, 0.5)  # never more than the speed itself
    assert pace((2, 0.5, 1), (3, 0.5, 1)) == (0.125, 0.25)


def test_a_short_stay_after_a_door_is_told_with_all_sightings_together():
    assert told([*steps(0.2, 0.02, 13), *[[]] * 7, *[[0.44]] * 6]) == (
        [("entered", "frame", 2.5, None), ("exited", "frame", 3.125, 0.625)], 1)


def test_the_zone_is_judged_also_by_what_was_seen_while_it_was_a_guess():
    zones = [{"name": n, "polygon": [[a, 0], [b, 0], [b, 1], [a, 1]]} for n, a, b in (("l", 0, 0.5), ("r", 0.5, 1))]
    assert told([*steps(0.09, 0.025, 17), *[[]] * 7, *[[0.53]] * 17], zones) == (
        [("entered", "l", 1.875, None), ("exited", "l", 4.875, 3.0), ("entered", "r", 4.875, None),
         ("exited", "r", 5.0, 0.125)], 1)


def test_who_sways_and_is_missed_for_a_while_is_one():
    pictures = [[] if i % 24 in range(8, 16) else [0.5 + 0.03 * math.sin(math.tau * i / 24)] for i in range(200)]
    assert told(pictures)[1] == 1
    assert tc.total(Tracker, "sways_before_a_bad_detector", 12, 8, "easy").clean >= 11


def test_a_merged_guess_gives_its_sightings_to_the_older_track_in_the_script():
    tr = follow(*WALK)
    first, holds = tr.tracks[0], {tr.tracks[0].track_id: Counter({0: 5})}
    tr.update([], at(0.625))
    tr.update([person(0.4)], at(0.75))
    guess, before = tr.tracks[1], tc._guesses(tr)
    holds[guess.track_id] = Counter({1: 1})
    tr.update([person(0.45)], at(0.875))
    tc._join(holds, before, tr)
    assert holds == {first.track_id: Counter({0: 5, 1: 1})}
    assert vars(tc.run(Tracker, "crowd", 42, 8, "hard"))["mixed"] >= 1


def gone_in(later=1.0, zones=(ZONE,), **kw):
    """One walked to the right for 2 s and was seen last at x = 0.5, at 2 s; `later` seconds of empty pictures."""
    tr = Tracker(parse_zones(list(zones)), **kw)
    for i in range(17):
        tr.update([person(0.1 + 0.025 * i)], at(i / 8))
    for i in range(1, round(later * 8)):
        tr.update([], at(2 + i / 8))
    return tr


@pytest.mark.parametrize("step, tracks", [
    (-0.025, 2),  # comes out and walks back: somebody else
    (0.025, 1),  # goes on the same way: taken for the same one, as before
    (0, 1), (0.001, 1), (-0.001, 1),  # stands there: the same one, who stopped
])
def test_who_is_where_one_walked_out_of_sight_is_judged_by_what_he_does(step, tracks):
    tr = gone_in()
    goes_on(tr, 3, 0.5, step, pictures=10)
    assert len(tr.tracks) == tracks and all(t.after is None for t in tr.tracks)


def test_in_at_a_door_and_out_of_it_are_two_visits_with_their_own_times():
    tr = gone_in(4.75)
    first = tr.tracks[0]
    out = goes_on(tr, 6.75, 0.5, -0.025, pictures=18) + tr.update([], at(30))
    assert [(m.action, m.track is first, m.direction) for m in out] == [
        ("exited", True, "right"), ("entered", False, "left"), ("exited", False, "left")]
    assert out[0].at == at(2) and out[2].at == at(6.75 + 17 / 8)


def test_who_stopped_out_of_sight_is_one_visit_also_if_it_is_known_only_after_the_five_seconds():
    tr = gone_in(4.75)
    first = tr.tracks[0]
    assert goes_on(tr, 6.75, 0.5, 0, pictures=12) == []
    assert tr.tracks == [first] and first.hits == 17 + 12


@pytest.mark.parametrize("empty, guess", [(5, False), (6, True)])
def test_it_is_a_guess_only_after_pictures_without_him_for_most_of_a_second(empty, guess):
    tr = gone_in((empty + 1) / 8)
    tr.update([person(0.5)], at(2 + (empty + 1) / 8))
    assert any(t.after for t in tr.tracks) is guess


def test_a_stream_that_stopped_or_a_clock_that_was_set_is_no_absence():
    for t in (6, -30):
        tr = gone_in(0)
        tr.update([person(0.5)], at(t))
        assert len(tr.tracks) == 1 and tr.tracks[0].after is None


def test_who_did_not_walk_is_the_same_one_at_once():
    tr = Tracker([])
    for i in range(17):
        tr.update([person(0.5 + 0.001 * (i % 2))], at(i / 8))
    for i in range(17, 30):
        tr.update([], at(i / 8))
    tr.update([person(0.5)], at(30 / 8))
    assert len(tr.tracks) == 1


def test_the_limits_of_the_guess_at_the_last_box():
    def judge(seconds, gone, down=0.0, speed=(0.5, 0.0)):
        old = tracker.Track("person", (0, 0, 0.5, 1), at(0), at(0), pace=speed)
        t = tracker.Track("person", (gone, down, 0.5 + gone, 1 + down), at(1), at(1), after=old, still=True,
                          seen=[(Detection("person", (0.0, 0.0, 0.5, 1.0), 0.9), at(1))])
        return t.goes_on(at(1 + seconds))

    assert [judge(0.9, 0), judge(1, 0), judge(0.5, 0.125), judge(0.5, 0.126), judge(0.5, -0.126)] == [
        None, True, None, True, False]
    assert judge(0.5, 0, 0.25) is None  # in heights of the box, not in widths
    assert [judge(0.5, 0, y, (0.0, -0.5)) for y in (0.26, -0.26)] == [False, True]

    assert judge(0.5, 0, 0.26) is False  # neither the same way nor back

    tr = gone_in(0)
    tr.update([], at(2.7))
    tr.update([person(0.5)], at(2.8))
    assert tr.tracks[1].after is tr.tracks[0]  # 0.7 s without him is enough

    def brisk(speed):
        return tracker.Track("person", (0, 0, 0.5, 1), at(0), at(0), pace=speed, speed=speed).brisk()
    assert [brisk(v) for v in ((0, 0), (0.125, 0.25), (0.126, 0), (-0.126, 0), (0, 0.26), (0, -0.26))] == [
        False, False, True, True, True, True]


def test_while_one_is_perhaps_found_again_the_next_in_the_row_does_not_become_him():
    tr = follow(*WALK)
    first = tr.tracks[0]
    tr.update([], at(0.625))
    tr.update([person(0.4), person(0.33)], at(0.75))  # the second is new, and near where the first was last
    tr.update([person(0.45), person(0.38)], at(0.875))
    assert first.box[0] == 0.45 and sorted((t.box[0], t.hits) for t in tr.tracks) == [(0.38, 2), (0.45, 7)]


def test_the_speed_is_the_mean_of_the_old_one_and_the_last_step_both_ways():
    tr = Tracker([])
    for t, x, y in ((0, 0.1, 0.5), (0.5, 0.15, 0.52), (1, 0.15, 0.56)):
        tr.update([person(x, y)], at(t))
    assert tr.tracks[0].speed == pytest.approx((0.05, 0.06))
    tr = Tracker([])
    tr.update([person(0.1)], at(0))
    assert tr.tracks[0].speed is None  # one sighting says nothing
    tr.update([person(0.1, w=0.12)], at(0.5))  # the middle counts, not one side
    assert tr.tracks[0].speed == pytest.approx((0.02, 0))


def test_two_pictures_at_almost_the_same_time_or_a_clock_set_back_give_no_speed():
    tr = follow((0, 0.1), (0.099, 0.12))
    assert tr.tracks[0].speed is None and tr.tracks[0].box[0] == 0.12
    tr.update([person(0.13)], at(0.15))  # measured from the first box on, not from the one before
    assert tr.tracks[0].speed == pytest.approx((0.2, 0))
    assert follow((0, 0.1), (0.1, 0.12)).tracks[0].speed == pytest.approx((0.2, 0))
    assert follow((0, 0.1), (0.1, 0.12), (0.2, 0.12)).tracks[0].speed == pytest.approx((0.1, 0))
    for back in (0.3, 30):
        tr = follow(*WALK)
        was = tr.tracks[0].speed
        tr.update([person(0.35)], at(0.5 - back))
        assert tr.tracks[0].speed == was and len(tr.tracks) == 1  # goes on with the speed it had
        tr.update([person(0.45)], at(0.75 - back))
        tr.update([person(0.5)], at(0.875 - back))
        assert len(tr.tracks) == 1


def test_two_who_meet_at_the_same_height_are_not_swapped():
    for cls, ways in ((tc.Before, ["stationary", "stationary"]), (Tracker, ["left", "right"])):
        tr, out = cls(parse_zones([ZONE])), []
        for i in range(33):
            a, b = 0.05 + 0.025 * i, 0.86 - 0.025 * i
            out += tr.update([person(a), person(b)], at(i / 8))
        out += tr.update([], at(20))
        assert [m.action for m in out] == ["entered", "entered", "exited", "exited"]
        assert sorted(m.direction for m in out[2:]) == ways, cls


def test_a_person_ahead_does_not_take_over_a_car_or_a_track_that_is_still_seen():
    tr = follow(*WALK)
    first = tr.tracks[0].track_id
    tr.update([person(0.4, kind="vehicle")], at(0.75))
    assert len(tr.tracks) == 2
    tr = follow(*WALK)
    tr.update([person(0.42), person(0.35)], at(0.625))  # the walker is where expected; the other is somebody new
    assert {t.box[0]: t.track_id == first or t.hits > 1 for t in tr.tracks} == {0.35: True, 0.42: False}


def test_it_looks_ahead_upwards_and_downwards_too():
    for sign in (1, -1):
        tr = Tracker([])
        for i in range(5):
            tr.update([Detection("animal", (0.4, 0.5 + sign * 0.05 * i, 0.5, 0.6 + sign * 0.05 * i), 0.9)], at(i / 8))
        y = 0.5 + sign * 0.3
        tr.update([Detection("animal", (0.4, y, 0.5, y + 0.1), 0.9)], at(0.75))
        y += sign * 0.05
        tr.update([Detection("animal", (0.4, y, 0.5, y + 0.1), 0.9)], at(0.875))
        assert len(tr.tracks) == 1, sign


def test_a_track_takes_one_box_and_an_overlap_of_just_the_limit_is_enough():
    tr = follow((0, 0.1))
    tr.update([person(0.11), person(0.13)], at(0.125))
    assert sorted((t.box[0], t.hits) for t in tr.tracks) == [(0.11, 2), (0.13, 1)]
    a, b = person(0.1), person(0.15)
    tr = Tracker([], min_iou=tracker.iou(a.box, b.box))
    tr.update([a], at(0))
    tr.update([b], at(0.125))
    assert len(tr.tracks) == 1


def test_what_did_not_change_the_clearest_view_the_five_seconds_and_a_clock_set_back_while_hidden():
    tr = Tracker(parse_zones([ZONE]))
    for i, (score, color) in enumerate(((0.5, "red"), (0.9, "blue"), (0.4, "white"), (0.9, "green"))):
        tr.update([Detection("vehicle", (0.1, 0.5, 0.4, 0.8), score, "car", color)], at(i))
    assert tr.tracks[0].color == "green"
    assert tr.update([], at(8)) == [] and [m.action for m in tr.update([], at(8.01))] == ["exited"]
    tr = follow(*[(i / 2, 0.1) for i in range(9)])
    assert tr.update([], at(-60)) == []
    [left] = tr.update([], at(-50))
    assert (left.at, left.dwell_s) == (at(-60), None)  # how long it was there is not known, which is not 0
    tr = Tracker([], max_age_s=0.5)
    tr.update([person(0.1)], at(0))
    tr.update([], at(-60))
    assert len(tr.tracks) == 1


def test_dwell_and_direction_of_a_fast_walker_with_gaps():
    tr, out = Tracker(parse_zones([ZONE])), []
    for i in range(20):  # 2.4 s, every third picture is missing
        out += tr.update([] if i % 3 == 2 else [person(0.02 + 0.046 * i)], at(i / 8))
    out += tr.update([], at(12))
    assert [(m.action, m.direction) for m in out] == [("entered", "right"), ("exited", "right")]
    # found again in the picture before that; it is known one picture later, and told with the right time
    assert out[0].at == at(15 / 8) and out[1].at == at(19 / 8) and out[1].dwell_s == 0.5


def test_the_speed_never_leaves_the_tracker():
    cam = CameraAdapter("cam", "n", {"source": 0, "zones": [ZONE], "hit_period_s": 0.1}, detector=object())
    for t, x in WALK:
        for m in cam.tracker.update([person(x)], at(t)):
            event = cam._event(m)
            assert set(event.metadata) == {"track_id", "direction"}
            assert event.provenance["adapter_version"] == "0.0.3" and "speed" not in repr(event.to_dict())
    assert cam.tracker.tracks[0].speed and "speed" not in repr(cam.tracker.tracks[0])


def test_the_dashboard_is_told_that_the_software_changed():
    """Every camera said 0.0.1 before. coverage.js says "Counts before and after may differ" for `software`."""
    site = Site(CoreService(":memory:"))
    site.running(30, "Porch")
    site.describe(0, "Porch", version="0.0.1")
    site.describe(10, "Porch", version=CameraAdapter.adapter_version)
    site.look(30)
    assert [c["what"] for c in site.ask(5, 30).changes] == ["software"]


# --- the made-up cases ------------------------------------------------------------------------------------------------
RUNS = 12


@pytest.mark.parametrize("name, fps, level, before, now", [  # runs with every count right: at most, at least
    ("walk_fast", 8, "easy", 8, 11),
    ("walk_fast", 8, "hard", 4, 9),
    ("walk_slow", 5, "hard", 9, 12),
    ("behind_close", 8, "hard", 8, 12),
    ("pass_at_other_heights", 8, "hard", 9, 12),
    ("one_stops", 8, "easy", 6, 12),
    ("hidden_1s", 8, "easy", 3, 12),
    ("bursts", 8, "hard", 9, 10),
    ("person_before_parked_car", 5, "hard", 6, 10),
    ("zones_that_touch", 5, "hard", 5, 10),
    ("other_just_ahead", 8, "easy", 2, 11),
    ("other_just_ahead_soon", 8, "easy", 4, 10),
    ("false_box_ahead", 8, "easy", 5, 11),
    ("door_1s", 8, "hard", 1, 10),
    ("door_2.5s", 8, "hard", 1, 10),
    ("door_4s", 8, "easy", 1, 10),
])
def test_cases_that_are_better_now(name, fps, level, before, now):
    was, new = (tc.total(x, name, RUNS, fps, level) for x in (tc.Before, Tracker))
    assert was.exact <= before and new.exact >= now, (was, new)


@pytest.mark.parametrize("fps", [8, 5, 2, 1])
def test_who_stands_or_walks_towards_the_camera_is_counted_as_before(fps):
    for name in ("walk_towards", "stand", "stand_where_zones_touch"):
        was, new = (tc.total(x, name, RUNS, fps, "easy") for x in (tc.Before, Tracker))
        assert new.exact >= was.exact >= RUNS - 3, (name, was, new)


def test_over_all_cases_fewer_are_missed_doubled_and_mixed():
    was, new = tc.Result(), tc.Result()
    for name in tc.TUNED:  # `run` also checks that every entry has its exit, with a dwell time that is not below 0
        for level in tc.LEVELS:
            was.add(tc.total(tc.Before, name, 4, 8, level))
            new.add(tc.total(Tracker, name, 4, 8, level))
    assert new.clean > 1.5 * was.clean
    assert new.missed < 0.7 * was.missed and new.double < 0.6 * was.double and new.mixed < 0.5 * was.mixed


def test_the_same_seeds_give_the_same_numbers():
    assert tc.total(Tracker, "crowd", 3, 8, "hard") == tc.total(Tracker, "crowd", 3, 8, "hard")


def test_fifty_tracks_cost_little():
    """A few milliseconds were measured; the limit is wide, for a busy machine."""
    import time

    tr, best = Tracker(parse_zones([ZONE])), 9.0
    for i in range(30):
        seen = [person(0.09 * (k % 10) + 0.002 * i, 0.5 + 0.1 * (k // 10)) for k in range(50)]
        began = time.perf_counter()
        tr.update(seen, at(i / 8))
        best = min(best, time.perf_counter() - began)
    assert len(tr.tracks) == 50 and best < 0.05


def test_the_script_prints_its_table(capsys):
    tc.main(["--runs", "2", "--fps", "8", "--level", "easy", "--case", "walk_fast"])
    assert "walk_fast" in capsys.readouterr().out


def test_the_limits_are_those_of_the_adr():
    assert (tracker.BRISK, tracker.STEADY_S, tracker.GONE_S, tracker.WAIT_S) == (0.25, 2.0, 0.7, 1.0)
    assert (tracker.AHEAD_S, tracker.GUESS_S, tracker.MIN_STEP_S, tracker.PROOF) == (1.0, 1.5, 0.1, 0.25)


@pytest.mark.parametrize("now", [True, False])
def test_a_guess_that_is_open_when_guessing_is_switched_off_ends_without_guessing(now):
    """Walks with the feet cut off, is hidden, is seen again, and the switch changes before it is known who it is."""
    tr, end = Tracker(parse_zones([ZONE])), at(len(UNSETTLED) / 8)
    for i, x in enumerate(UNSETTLED):
        assert not tr.update([] if x is None else [feet(x, 1.0)], at(i / 8))
    assert tr.tracks[1].after
    tr.guess = now
    assert tr.update([feet(0.3, 1.0)], end) == [] and bool(tr.tracks[-1].after) is now
    assert [m.action for m in tr.settle()] == (["entered"] if now else [])


INSIDE = [("private", 0, 1, 0.4, 0.97), ("frame", 0, 1, 0, 1)], [("private", 0, 0.6, 0.3, 1), ("frame", 0, 1, 0, 1)]


def pictures(seed):
    """Up to four who pace, walk or stop with the feet always in the protected zone or cut off, now and then only one
    or both sides of the body, and a detector that fails for up to 2 s."""
    r = random.Random(seed)
    zones, fps, dark = r.choice(INSIDE), r.choice((8, 5, 3, 2)), 0.0
    right = zones[0][2]
    people = [(r.random() < 0.4, r.uniform(0.1, right - 0.1), r.choice((-1, 1)) * r.uniform(0.05, 0.4), r.uniform(0, 5),
               r.uniform(0.5, 0.965) if r.random() < 0.5 else 1.0, r.uniform(1, 4)) for _ in range(r.randint(1, 4))]
    shown = []
    for k in range(12 * fps):
        dark = r.uniform(0.3, 2) if r.random() < 0.3 / fps else dark - 1 / fps
        found = []
        for paces, x, v, start, low, rest in people:
            t = k / fps - start
            if t < 0 or dark > 0 or r.random() < 0.12 or (t + rest) % 5 < 1:
                continue
            if paces:
                way = (v * t) % (2 * (right - 0.2))
                x = 0.1 + min(way, 2 * (right - 0.2) - way)
            else:
                x += v * min(t, rest)
            if 0.1 <= x <= right - 0.1:
                sides = [(-0.07, -0.02), (0.02, 0.07)]
                for a, b in r.sample(sides, r.randint(1, 2)) if r.random() < 0.3 else [(-0.07, 0.07)]:
                    found.append(Detection("motion", (x + a, low - 0.4, x + b, low), 0.9))
        shown.append((at(k / fps), found))
    shown.append((at(60), []))
    return parse_zones([{"name": n, "polygon": [[a, c], [b, c], [b, d], [a, d]]} for n, a, b, c, d in zones]), shown


@pytest.mark.parametrize("known", [None, frozenset({"private"})])
def test_who_is_always_in_a_protected_zone_is_told_of_in_no_other(known):
    told = Counter()
    for seed in range(400):
        zones, shown = pictures(seed)
        tr = Tracker(zones)
        tr.guess, tr.protected = False, known
        told.update(m.zone for now, found in shown for m in tr.update(found, now))
    assert told["private"] > 400 and not told["frame"]


class OldPairs:
    """Who goes on with which box in camera version 0.0.1 (ad5712a): the last box only, for `max_age_s`."""

    def __init__(self):
        self.tracks = []  # kind, box, first seen, last seen, sightings

    def update(self, detections, now):
        found = sorted(((iou(t[1], d.box), i, j) for i, t in enumerate(self.tracks)
                        for j, d in enumerate(detections) if t[0] == d.kind), reverse=True)
        old, new = set(), set()
        for score, i, j in found:
            if score >= 0.2 and i not in old and j not in new:
                old.add(i)
                new.add(j)
                t = self.tracks[i]
                self.tracks[i] = t[0], detections[j].box, t[2], now, t[4] + 1
        self.tracks += [(d.kind, d.box, now, now, 1) for j, d in enumerate(detections) if j not in new]
        self.tracks = [t for t in self.tracks if (now - t[3]).total_seconds() <= 5]


class OldZones(Tracker):
    """Version 0.0.1 in full: the last sighting alone decides about the first zone."""

    def _seen_in(self, t, now):
        return None


def shaken(seed, shown):
    """The same pictures, but the lower edge is found wrongly, or only the upper body."""
    r = random.Random(seed)
    for now, found in shown:
        out = []
        for d in found:
            a, top, b, low = d.box
            low = r.uniform(top + 0.1, low) if r.random() < 0.2 else min(1.0, low + r.gauss(0, 0.02))
            out.append(Detection(d.kind, (a, top, b, low), 0.9))
        yield now, out


@pytest.mark.parametrize("known", [None, frozenset({"private"})])
def test_beside_a_protected_zone_tracks_are_those_of_before_and_nothing_more_is_told(known):
    scenes, before, after = 0, 0, 0
    for seed in range(400):
        zones, shown = pictures(seed)
        tr, old, reference = Tracker(zones), OldZones(zones), OldPairs()
        tr.guess, old.guess, tr.protected = False, False, known
        told = [Counter(), Counter()]
        for now, found in shaken(seed, shown):
            for k, x in enumerate((old, tr)):
                told[k].update(m.zone for m in x.update(found, now) if m.action == "entered")
            reference.update(found, now)
            assert [(t.kind, t.box, t.first_seen, t.last_seen, t.hits) for t in tr.tracks] == reference.tracks
        scenes += bool(told[1]["frame"] and not told[0]["frame"])
        before, after = before + told[0]["frame"], after + told[1]["frame"]
    assert scenes == 0 and after < before / 2


def test_when_the_switch_changes_nothing_is_guessed_of_the_time_it_was_off():
    told = 0
    for seed in range(400):
        zones, shown = pictures(seed)
        tr, r, might = Tracker(zones), random.Random(seed), {}
        for now, found in shown:
            tr.guess = tr.guess != (r.random() < 0.08)
            might[now] = tr.guess
            out = tr.update(found, now)
            assert tr.guess or all(t.seen is None and t.after is None for t in tr.tracks)
            for m in out:
                if m.action == "entered" and not (tr.guess and might[m.at]):
                    box, told = m.view.box, told + 1
                    assert next(z.name for z in zones if z.contains((box[0] + box[2]) / 2, box[3])) == m.zone
    assert told > 100


def test_new_zones_make_no_entry_out_of_the_guesses_of_a_camera_with_a_protected_zone():
    def low(name):
        return {**ZONE, "name": name}

    for protected in (frozenset(), frozenset({"old"})):
        camera = CameraAdapter("cam", "n", {"source": "x", "hit_period_s": 1, "zones": [low("old")]}, detector=Given())
        camera.protected_zones = protected
        for i, x in enumerate(UNSETTLED):
            camera._detector.boxes = [] if x is None else [feet(x, 1.0)]
            camera._process(np.zeros((24, 32, 3), np.uint8), at(i / 8))
        assert camera.tracker.guess is not bool(protected) and any(t.after for t in camera.tracker.tracks) is not bool(
            protected)
        camera.apply_remote("zones", [low("new")])
        assert [m.zone for m in camera._collect()] == ([] if protected else ["old"])
