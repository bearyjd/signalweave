import gc
import math
import os
import random
import time
import tracemalloc
import weakref
from datetime import datetime, timedelta, timezone

import pytest

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")

from signalweave_adapter_vision import zones as zones_module
from signalweave_adapter_vision.camera import CameraAdapter
from signalweave_adapter_vision.coverage import box_masked, masked
from signalweave_adapter_vision.detector import Detection, YoloxDetector, dominant_color
from signalweave_adapter_vision.tracker import Track, Tracker, direction
from signalweave_adapter_vision.zones import Blackout, _segment_distance, _to_keep, apply_masks, near, parse_zones
from signalweave_events import validate_event
from signalweave_events.privacy import violation

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)
DRIVE = {"name": "driveway", "polygon": [[0, 0.5], [1, 0.5], [1, 1], [0, 1]]}
MASK = {"name": "neighbor", "polygon": [[0, 0], [0.5, 0], [0.5, 1], [0, 1]]}


def at(s):
    return T0 + timedelta(seconds=s)


def car(x, y=0.8, score=0.9):
    return Detection("vehicle", (x, y - 0.2, x + 0.3, y), score, "car", "red")


def test_zone_entry_dwell_exit_and_occlusion():
    tr = Tracker(parse_zones([DRIVE]), min_hits=3, max_age_s=5)
    assert tr.update([car(0.1)], at(0)) == [] and tr.update([car(0.12)], at(1)) == []
    [entered] = tr.update([car(0.14)], at(2))
    assert (entered.action, entered.zone) == ("entered", "driveway")
    assert tr.update([], at(4)) == []  # briefly hidden: still the same visit
    assert tr.update([car(0.3)], at(6)) == []
    [left] = tr.update([], at(20))
    assert left.action == "exited" and left.dwell_s == 4 and left.direction == "right"


@pytest.mark.parametrize("back", [2.5, 30, 3600])
def test_a_clock_set_back_while_somebody_is_in_a_zone_gives_no_dwell_time(back):
    """How long it was is not known then: no number, and never one below 0. The exit still comes."""
    tr = Tracker(parse_zones([DRIVE]), min_hits=3, max_age_s=5)
    for i in range(3):
        entered = tr.update([car(0.1)], at(i))
    assert [m.action for m in entered] == ["entered"]
    moves = [m for i in range(3) for m in tr.update([car(0.1)], at(3 + i - back))]
    moves += tr.update([], at(20 - back))
    assert [(m.action, m.zone, m.dwell_s) for m in moves] == [("exited", "driveway", None)]


def test_a_clock_set_back_just_after_an_entry_does_not_lose_the_exit():
    tr = Tracker(parse_zones([DRIVE]), min_hits=3, max_age_s=5)
    for i in range(3):
        tr.update([car(0.1)], at(100 + i))
    tr.update([car(0.1)], at(99.5))  # its last sighting is now before its first one
    assert [(m.action, m.dwell_s) for m in tr.update([], at(120))] == [("exited", None)]


def test_one_frame_false_positive_is_ignored_and_returning_is_a_new_track():
    tr = Tracker(parse_zones([DRIVE]), min_hits=3, max_age_s=2)
    tr.update([car(0.5)], at(0))
    assert tr.update([], at(10)) == []
    ids = []
    for start in (20, 60):
        for i in range(3):
            out = tr.update([car(0.5)], at(start + i))
        ids.append(out[0].track.track_id)
        tr.update([], at(start + 20))
    assert ids[0] != ids[1]  # no re-identification across visits


def _visits(zones, low, kind="person", x=0.4):
    """Who stands there for 6 s, the lower edge of the box at `low`, and then goes."""
    tr, out = Tracker(parse_zones(zones)), []
    for i in range(60):
        seen = [Detection(kind, (x, 0.3, x + 0.2, low), 0.9)] if i < 24 else []
        out += [(e.action, e.zone) for e in tr.update(seen, at(i / 4))]
    return out


@pytest.mark.parametrize("kind", ["person", "vehicle", "motion"])
@pytest.mark.parametrize("low", [0.9, 0.999, 1.0])
def test_somebody_whose_feet_the_picture_cuts_off_is_counted(low, kind):
    frame = {"name": "frame", "polygon": _box(0, 0, 1, 1)}
    assert _visits([frame], low, kind) == [("entered", "frame"), ("exited", "frame")]
    assert _visits([DRIVE], low, kind) == [("entered", "driveway"), ("exited", "driveway")]


def test_a_zone_drawn_by_hand_almost_to_the_lower_edge_holds_cut_off_feet():
    left, right = ({"name": n, "polygon": _box(a, 0.5, b, 0.985)} 
                   for n, a, b in (("left", 0, 0.49), ("right", 0.49, 1)))
    assert _visits([left, right], 1.0) == [("entered", "right"), ("exited", "right")]
    assert _visits([right, left], 1.0, x=0.1) == [("entered", "left"), ("exited", "left")]
    # feet that are in the picture are where they are, and a zone that ends well above the edge does not reach down
    assert _visits([left, right], 0.995) == []
    assert _visits([{"name": "far", "polygon": _box(0, 0.2, 1, 0.9)}], 1.0) == []
    # in the order of the list, as everywhere: a private zone that ends just above the edge keeps its people
    frame = {"name": "frame", "polygon": _box(0, 0, 1, 1)}
    assert _visits([right, frame], 1.0) == [("entered", "right"), ("exited", "right")]
    assert _visits([frame, right], 1.0) == [("entered", "frame"), ("exited", "frame")]
    tr, out = Tracker(parse_zones([right, frame])), []
    for i, low in enumerate([1.0] * 4 + [0.98] * 4 + [1.0] * 4):
        out += tr.update([Detection("person", (0.4, 0.3, 0.6, low), 0.9)], at(i))
    assert [(e.action, e.zone) for e in out] == [("entered", "right")]


def test_cut_off_feet_stay_in_the_zone_they_are_in():
    zones = [{"name": "step", "polygon": _box(0, 0.97, 1, 0.98)}, {"name": "porch", "polygon": _box(0, 0.5, 1, 0.99)}]
    for last in (0.949, 0.985):
        tr, out = Tracker(parse_zones(zones)), []
        for i, low in enumerate([0.985] * 4 + [1.0] * 4 + [last] * 4):
            out += tr.update([Detection("person", (0.4, 0.3, 0.6, low), 0.9)], at(i))
        assert [(e.action, e.zone) for e in out] == [("entered", "porch")]


def test_cut_off_feet_do_not_leave_a_private_zone_for_a_strip_at_the_edge():
    zones = [{"name": "strip", "polygon": _box(0, 0.99, 1, 1)}, {"name": "private", "polygon": _box(0, 0.4, 1, 0.99)}]
    tr, out = Tracker(parse_zones(zones)), []
    for i, low in enumerate([0.989] * 4 + [1.0] * 4 + [0.989] * 4):
        out += tr.update([Detection("person", (0.4, 0.3, 0.6, low), 0.9)], at(i))
    assert [(e.action, e.zone) for e in out] == [("entered", "private")]


def test_cut_off_feet_go_into_a_private_zone_listed_first():
    left, band, frame = ({"name": n, "polygon": p} for n, p in (
        ("private", _box(0, 0, 0.5, 1)), ("private", _box(0, 0.985, 1, 0.995)), ("frame", _box(0, 0, 1, 1))))

    def zones_of(zones, path):
        tr, out = Tracker(parse_zones(zones)), []
        for i, (x, low) in enumerate(path):
            out += tr.update([Detection("person", (x - 0.1, 0.3, x + 0.1, low), 0.9)], at(i))
        return [(e.action, e.zone) for e in out]

    low, thin = ({"name": "private", "polygon": p} for p in (_box(0, 0.99, 0.5, 1), _box(0, 0.988, 1, 0.989)))
    assert zones_of([low, frame], [(0.51, 1.0)] * 4 + [(0.4, 1.0)] * 7) == [
        ("entered", "frame"), ("exited", "frame"), ("entered", "private")]
    assert zones_of([thin, frame], [(0.4, 1.0)] * 6) == [("entered", "private")]
    # a zone is certain only if the feet were seen at every look that led to it
    walk = [(0.45, 1.0)] * 3 + [(0.55, 1.0)] * 2 + [(0.55, 0.98)] + [(0.45, 1.0)] * 6
    assert zones_of([left, frame], walk) == [("entered", "private"), ("exited", "private"), ("entered", "frame"),
                                             ("exited", "frame"), ("entered", "private")]
    # who was seen in a private zone that ends too far above the edge is not guessed into the frame
    short = {"name": "private", "polygon": _box(0, 0.4, 1, 0.979)}
    for looks in (1, 2, 4):
        assert ("entered", "frame") not in zones_of([short, frame], [(0.5, 0.975)] * looks + [(0.5, 1.0)] * 8)
    # looks at the feet count from the first one, also before the visit is told
    strip, most = ({"name": n, "polygon": p}
                   for n, p in (("strip", _box(0, 0.99, 1, 1)), ("private", _box(0, 0.4, 1, 0.99))))
    # and they end a guess that the margin would hold
    assert zones_of([strip, most], [(0.5, 1.0)] * 4 + [(0.5, 0.98)] * 3 + [(0.5, 1.0)] * 4) == [
        ("entered", "strip"), ("exited", "strip"), ("entered", "private")]
    walk = [(0.5, y) for y in (1.0, 0.985, 0.985, 0.985, 1.0, 1.0, 1.0, 1.0)]
    assert zones_of([strip, most], walk) == [("entered", "private")]
    # looks at the feet in the private zone do not speak for the frame around it
    walk = [(0.52, 1.0)] * 4 + [(0.52, 0.98)] * 2 + [(0.48, 0.98)] + [(0.45, 1.0)] * 3
    assert zones_of([left, frame], walk)[-1] == ("entered", "private")
    # one look at the feet does not make a guess certain, three do
    assert zones_of([left, frame], [(0.51, 1.0)] * 4 + [(0.51, 0.98)] + [(0.45, 1.0)] * 5)[-1] == ("entered", "private")
    assert zones_of([left, frame], [(0.51, 1.0)] * 4 + [(0.51, 0.98)] * 3 + [(0.45, 1.0)] * 5) == [("entered", "frame")]
    # seen in the frame, then cut off: it stays there, as nobody knows where the feet went
    assert zones_of([low, frame], [(0.4, 0.95)] * 4 + [(0.4, 1.0)] * 7) == [("entered", "frame")]
    walk = [(x, 1.0) for x in (0.55, 0.53, 0.51, 0.46, *[0.4] * 6)]
    assert zones_of([left, frame], walk)[-1] == ("entered", "private")
    assert zones_of([left, frame], [(0.4, 1.0)] * 6) == [("entered", "private")]
    assert zones_of([band, frame], [(0.5, 1.0)] * 4 + [(0.5, 0.99)] * 6) == [("entered", "private")]


def _seen(guess, *looks, kind="person", polygon=None):
    """Zones entered by who is seen at (x, low), or not at all (None), once a second."""
    tr, out = Tracker(parse_zones([{"name": "private", "polygon": polygon or _box(0, 0, 0.5, 0.97)},
                                   {"name": "frame", "polygon": _box(0, 0, 1, 1)}])), []
    tr.guess = guess
    for i, look in enumerate(looks):
        seen = [Detection(kind, (look[0] - 0.1, 0.3, look[0] + 0.1, look[1]), 0.9)] if look else []
        out += tr.update(seen, at(i))
    return [e.zone for e in out if e.action == "entered"]


def test_without_guesses_nobody_leaves_a_private_zone_because_the_feet_are_cut_off():
    lost = [(0.25, 0.94)] * 5 + [None] * 10 + [(0.25, 1.0)] * 9
    margin = [(0.25, y) for y in (1.0, 1.0, 0.96, 0.975, 0.975, 0.975, 0.975)]
    side = [(0.49, 1.0), (0.49, 1.0), (0.49, 0.95), *[(0.505, 0.95)] * 4]
    for looks, polygon in ((lost, None), (margin, None), (side, _box(0, 0, 0.5, 1))):
        assert _seen(False, *looks, polygon=polygon) == ["private"]
        assert "frame" in _seen(True, *looks, polygon=polygon)
    assert _seen(False, *[(0.7, 1.0)] * 9) == [] and _seen(False, *[(0.7, 0.99)] * 9) == ["frame"]


def test_a_step_to_the_lower_edge_is_as_long_as_it_looks():
    up, down = Track("person", (0.4, 0.3, 0.6, 0.95), at(0), at(0)), Track("person", (0.4, 0.3, 0.6, 1.0), at(0), at(0))
    assert (direction(up.foot, down.foot), direction(down.foot, up.foot)) == ("down", "up")
    assert direction(down.foot, down.foot) == "stationary"


def _rule_before_guesses(tr, t):
    """The zone of a track up to camera version 0.0.1, before it was debounced."""
    x, y = (t.box[0] + t.box[2]) / 2, t.box[3]
    hit = next((i for i, z in enumerate(tr.zones) if z.contains(x, y)), None)
    current = next((i for i, z in enumerate(tr.zones) if z.name == t.zone), None)
    if current is not None and (hit is None or hit >= current) and near(tr.zones[current], x, y, tr.margin):
        return t.zone
    return None if hit is None else tr.zones[hit].name


class _BeforeGuesses(Tracker):
    """One shaken box is enough for the first zone."""

    def _zone_of(self, t):
        return _rule_before_guesses(self, t)

    def _seen_in(self, t, now):
        return None


@pytest.mark.parametrize("shake, before, now", [(0.0, 0, 0), (0.01, 5, 0), (0.03, 100, 40)])
@pytest.mark.parametrize("low", [0.78, 1.0])
@pytest.mark.parametrize("known", [None, frozenset({"private"})])
def test_who_is_in_a_protected_zone_is_hardly_told_of_beside_it_if_the_edge_shakes(shake, before, now, low, known):
    """Feet always 0.02 inside, or below the picture. Before: at least so many public entries; now at most."""
    zones = parse_zones([{"name": "private", "polygon": _box(0, 0.3, 1, 0.8 if low < 1 else 1)},
                         {"name": "frame", "polygon": _box(0, 0, 1, 1)}])
    told = [0, 0]
    for seed in range(150):
        r, both = random.Random(seed), (_BeforeGuesses(zones), Tracker(zones))
        for tr in both:
            tr.guess, tr.protected = False, known
        for i in range(100):
            x, seen = 0.5 - 0.4 * math.cos(i / 8 * 1.2), []
            if r.random() > 0.07:
                seen = [Detection("person", (x - 0.05, 0.38, x + 0.05, min(1.0, low + r.gauss(0, shake))), 0.9)]
            for k, tr in enumerate(both):
                told[k] += sum((e.action, e.zone) == ("entered", "frame") for e in tr.update(seen, at(i / 8)))
    if low == 1.0:
        assert told == [0, 0]
    else:
        assert told[0] >= before and told[1] <= now


def _first_zones(protected, *looks):
    """Zones entered by who is seen once a second with the feet at x: a up to 0.3, private up to 0.6, then b."""
    tr = Tracker(parse_zones([{"name": n, "polygon": _box(x, 0, y, 1)}
                              for n, x, y in (("a", 0, 0.3), ("private", 0.3, 0.6), ("b", 0.6, 1))]))
    tr.guess, tr.protected = False, protected
    return [e.zone for i, x in enumerate(looks)
            for e in tr.update([Detection("person", (x - 0.5, 0.3, x + 0.5, 0.9), 0.9)], at(i))
            if e.action == "entered"]


def test_only_feet_in_a_protected_zone_make_the_last_sighting_too_little():
    known = frozenset({"private"})
    assert _first_zones(known, 0.2, 0.2, 0.7) == ["b"]  # two public zones
    assert _first_zones(None, 0.2, 0.2, 0.7) == []  # nobody said which one is protected
    assert _first_zones(known, 0.4, 0.4, 0.7) == _first_zones(known, 0.4, 0.2, 0.7) == []
    assert _first_zones(known, 0.2, 0.2, 0.4) == ["private"]  # into the protected one at once
    assert _first_zones(None, 0.2, 0.2, 0.4) == []
    assert _first_zones(known, 0.4, 0.4, 0.7, 0.7, 0.7) == ["b"]


def test_a_zone_changes_after_exactly_the_span():
    tr = Tracker(parse_zones([{"name": n, "polygon": _box(x, 0, x + 0.5, 1)} for n, x in (("l", 0), ("r", 0.5))]))
    told = [(e.zone, e.at) for i in range(12) for e in tr.update(
        [Detection("person", (x - 0.2, 0.3, x + 0.2, 0.9), 0.9)
         for x in [0.4 if i < 6 else 0.6]], at(i * 0.6)) if e.action == "entered"]
    assert told == [("l", at(1.8)), ("r", at(5.4))]


def test_an_entry_with_feet_that_were_seen_is_no_guess():
    """In l, then twice in r: entered r. Then cut off within the margin of r, where l could have the feet: still r."""
    tr = Tracker(parse_zones([{"name": n, "polygon": _box(x, 0, x + 0.5, 1)} for n, x in (("l", 0), ("r", 0.5))]))
    told = []
    for i, (x, low) in enumerate([(0.47, 0.9), (0.52, 0.9), (0.52, 0.9), *[(0.49, 1.0)] * 6]):
        told += [e.zone for e in tr.update([Detection("person", (x - 0.2, 0.3, x + 0.2, low), 0.9)], at(i))]
        assert not tr.tracks[0].guessed
    assert told == ["r"]


def test_the_first_zone_beside_a_protected_one_needs_more_than_the_last_sighting():
    assert _seen(False, (0.25, 0.9), (0.25, 0.9), (0.25, 0.99)) == []
    assert _seen(True, (0.25, 0.9), (0.25, 0.9), (0.25, 0.99)) == ["frame"]
    assert _seen(False, (0.25, 0.9), *[(0.25, 0.99)] * 2) == []
    assert _seen(False, (0.25, 0.9), *[(0.25, 0.99)] * 3) == ["frame"]  # out there for as long as a change takes
    assert _seen(False, (0.25, 0.99), *[(0.25, 0.9)] * 3) == ["private"]
    assert _seen(False, *[(0.25, 0.99)] * 3) == ["frame"]


@pytest.mark.parametrize("told, guess", [(None, False), ((), True), (("elsewhere",), True), (("private",), False)])
def test_a_camera_guesses_only_if_it_knows_that_none_of_its_zones_is_protected(told, guess):
    cam = CameraAdapter("cam", "n", {"source": "none.mp4", "zones": [
        {"name": "private", "polygon": _box(0, 0, 0.5, 0.97)}, {"name": "frame", "polygon": _box(0, 0, 1, 1)}]})
    if told is not None:
        cam.protected_zones = frozenset(told)  # as the node sets it, after the camera was made
    # two strips at the sides of somebody who moves, as motion is found, beside a narrow private zone
    boxes = [Detection("motion", (x, 0.3, x + 0.02, 1.0), 0.9) for x in (0.15, 0.6)]
    cam._detector = type("D", (), {"detect": lambda self, frame: boxes})()
    for i in range(8):
        cam._process(np.zeros((40, 40, 3), np.uint8), at(i))
    assert {e.zone for e in cam._events} == ({"frame"} if guess else set())
    assert cam.tracker.guess is guess and cam.tracker.protected == (None if told is None else frozenset(told))


@pytest.mark.parametrize("low", [0.9, 0.99, 1.0])
def test_the_margin_holds_at_every_polygon_of_a_name(low):
    zones = parse_zones([{"name": "private", "polygon": _box(0, 0.5, 0.2, 1)},
                         {"name": "private", "polygon": _box(0.4, 0.5, 0.6, 1)},
                         {"name": "frame", "polygon": _box(0, 0, 1, 1)}])
    tr, out = Tracker(zones), []
    for i, (x, y) in enumerate([(0.59, low)] * 4 + [(0.61, 1.0 if low > 0.9 else low)] * 4 + [(0.59, low)] * 4):
        out += tr.update([Detection("person", (x - 0.1, 0.3, x + 0.1, y), 0.9)], at(i))
    assert [(e.action, e.zone) for e in out] == [("entered", "private")]


def test_cut_off_feet_under_a_mask_leave_no_trace_in_the_zone_suggestions():
    t = Track("person", (0.1, 0.3, 0.3, 1.0), at(0), at(0))
    assert masked(parse_zones([MASK]), t.foot)
    assert 0 < t.foot[1] < 1 and Track("person", (0.1, 0.3, 0.3, 0.8), at(0), at(0)).foot[1] == 0.8


def test_masked_pixels_are_black_and_input_is_untouched():
    frame = np.full((100, 200, 3), 255, np.uint8)
    out = apply_masks(frame, parse_zones([MASK]))
    assert out[:, :99].max() == 0 and out[:, 102:].min() == 255 and frame.min() == 255


def _box(x1, y1, x2, y2):
    return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]


STAR = [[0.5, 0.0], [0.8, 1.0], [0.0, 0.4], [1.0, 0.4], [0.2, 1.0]]  # its line crosses itself around the middle


@pytest.mark.parametrize("polygons, inside", [
    ([_box(0.1, 0.1, 0.6, 0.6), _box(0.3, 0.3, 0.8, 0.8)], (0.45, 0.45)),
    ([_box(0.1, 0.1, 0.6, 0.6)] * 2, (0.3, 0.3)),
    ([_box(0.0, 0.0, 1.0, 1.0), _box(0.4, 0.4, 0.6, 0.6)], (0.5, 0.5)),
    ([_box(0.1, 0.1, 0.6, 0.6), _box(0.3, 0.3, 0.8, 0.8), _box(0.2, 0.2, 0.5, 0.5)], (0.45, 0.45)),
    ([STAR], (0.5, 0.55)),
    ([_box(0.1, 0.1, 0.6, 0.6) * 2], (0.3, 0.3)),  # the same way round twice
])
def test_what_two_masks_cover_is_as_black_as_what_one_does(polygons, inside):
    frame = np.full((120, 160, 3), 200, np.uint8)
    masks = parse_zones([{"name": f"m{n}", "polygon": p} for n, p in enumerate(polygons)])
    out = apply_masks(frame, masks)
    assert not out[round(inside[1] * 119), round(inside[0] * 159)].any()
    alone = [apply_masks(frame, [m]) for m in masks]
    assert (out == np.minimum.reduce(alone)).all(), "each mask hides the same with others as without"
    assert (frame == 200).all(), "the frame itself is not changed"


@pytest.mark.parametrize("polygon, inside", [(STAR, (0.5, 0.55)), (_box(0.1, 0.1, 0.6, 0.6) * 2, (0.3, 0.3)),
                                             (_box(0.1, 0.1, 0.6, 0.6), (0.3, 0.3))])
def test_what_is_blacked_out_also_counts_as_masked(polygon, inside):
    """Else the zone editor could suggest a zone within a mask."""
    masks = parse_zones([{"name": "m", "polygon": polygon}])
    x, y = inside
    assert masked(masks, inside) and box_masked(masks, (x - 0.01, y - 0.01, x + 0.01, y + 0.01))
    assert not masked(masks, (0.95, 0.02))


RING = [[0, 0], [1, 0], [1, 0.490], [0.9, 0.490], [0.9, 0.1], [0.1, 0.1], [0.1, 0.9], [0.9, 0.9], [0.9, 0.494],
        [1, 0.494], [1, 1], [0, 1]]  # its narrow opening closes in the pixels of a small frame
SEAM = [[0, 0], [1, 0], [1, 1], [0, 1], [0, 0], [0.1, 0.1], [0.1, 0.9], [0.9, 0.9], [0.9, 0.1], [0.1, 0.1]]


@pytest.mark.parametrize("ring", [RING, [*RING, RING[0]], RING[::-1], SEAM])
def test_a_mask_around_an_open_place_leaves_it_open(ring):
    out = apply_masks(np.full((240, 320, 3), 200, np.uint8), parse_zones([{"name": "ring", "polygon": ring}]))
    assert (out[30:210, 40:280] == 200).all() and not out[:20].any() and not out[:, :25].any()


def test_masks_hide_all_that_is_inside_at_any_size():
    rng = np.random.default_rng(7)
    for n in range(60):
        h, w = (int(v) for v in rng.integers(2, 90, 2))
        polygon = rng.random((int(rng.integers(3, 9)), 2)).tolist()
        [zone] = parse_zones([{"name": "m", "polygon": polygon}])
        sides = list(zip(zone.polygon, zone.polygon[1:] + zone.polygon[:1], strict=True))
        out = apply_masks(np.full((h, w), 200, np.uint8), [zone])
        for y in range(h):
            for x in range(w):
                at = x / (w - 1), y / (h - 1)
                if min(_segment_distance(*at, *side) for side in sides) < 1.5 / min(h - 1, w - 1):
                    continue  # a corner is moved to the nearest pixel
                assert out[y, x] == 0 or not zone.contains(*at), (n, x, y)


def test_the_masks_of_a_large_frame_need_little_memory():
    [zone] = parse_zones([MASK])
    tracemalloc.start()
    keep = _to_keep([zone], 2160, 3840)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert not keep[:, :1900].any() and peak < 2 * 3840 * 2160 * 3, "less than two copies of the frame"


def test_a_mask_with_many_corners_does_not_hold_up_the_camera():
    round_ = [[0.5 + 0.4 * math.cos(a / 13000 * math.tau), 0.5 + 0.4 * math.sin(a / 13000 * math.tau)]
              for a in range(13000)]
    began = time.monotonic()
    out = apply_masks(np.full((240, 320, 3), 200, np.uint8), parse_zones([{"name": "round", "polygon": round_}]))
    assert not out[120, 160].any() and out[5, 5].all() and time.monotonic() - began < 10


def test_masks_follow_the_size_of_the_frame_and_are_drawn_once_for_it(monkeypatch):
    drawn, real = [], zones_module._to_keep
    monkeypatch.setattr(zones_module, "_to_keep", lambda *a: drawn.append(a[1:]) or real(*a))
    hide, masks = Blackout(), parse_zones([{"name": "left", "polygon": _box(0, 0, 0.5, 1)}])
    for h, w in ((120, 160), (120, 160), (48, 64), (120, 160)):
        out = hide(np.full((h, w, 3), 200, np.uint8), masks)
        assert not out[:, :w // 2 - 1].any() and (out[:, w // 2 + 1:] == 200).all()
    assert drawn == [(120, 160), (48, 64), (120, 160)]


def test_masks_that_change_while_the_camera_runs_are_drawn_again():
    hide, frame = Blackout(), np.full((101, 157, 3), 200, np.uint8)
    masks = parse_zones([{"name": "left", "polygon": _box(0, 0, 0.3, 1)}])
    assert hide(frame, masks)[:, 100:].all()
    masks.extend(parse_zones([{"name": "right", "polygon": _box(0.6, 0, 1, 1)}]))
    assert not hide(frame, masks)[:, 100:].any()
    masks[1] = parse_zones([{"name": "right", "polygon": _box(0.9, 0, 1, 1)}])[0]
    out = hide(frame, masks)
    assert out[:, 100:135].all() and not out[:, 145:].any()
    assert hide(frame, []) is frame


def test_a_camera_that_is_gone_keeps_no_drawn_masks():
    hide = Blackout()
    hide(np.zeros((48, 64, 3), np.uint8), parse_zones([MASK]))
    kept = weakref.ref(hide._drawn[1])
    del hide
    gc.collect()
    assert kept() is None


def test_bad_polygons_are_refused():
    with pytest.raises(ValueError):
        parse_zones([{"name": "z", "polygon": [[0, 0], [2, 0], [1, 1]]}])


@pytest.mark.parametrize("bgr,name", [((0, 0, 220), "red"), ((220, 60, 20), "blue"), ((10, 10, 10), "black"),
                                      ((240, 240, 240), "white")])
def test_dominant_color(bgr, name):
    assert dominant_color(np.full((50, 50, 3), bgr, np.uint8), (0, 0, 1, 1)) == name


class SpyDetector:
    def __init__(self):
        self.max_left = 0

    def detect(self, frame):
        self.max_left = max(self.max_left, int(frame[:, : frame.shape[1] // 2 - 2].max()))
        return [car(0.6)]


def video(path, frames):
    w = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 5, (320, 240))
    for f in frames:
        w.write(f)
    w.release()


def test_camera_masks_before_detection_and_preview_and_emits_valid_events(tmp_path):
    video(tmp_path / "v.avi", [np.full((240, 320, 3), 200, np.uint8)] * 6)
    spy, preview = SpyDetector(), tmp_path / "p.jpg"
    cam = CameraAdapter("cam", "n", {"source": str(tmp_path / "v.avi"), "masks": [MASK], "zones": [DRIVE],
                                     "preview_path": str(preview), "preview_period_s": 0}, detector=spy)
    events = [e for i in range(6) for e in cam.poll(at(i))]
    assert spy.max_left <= 8  # JPEG noise only
    assert cv2.imread(str(preview))[:, :300].max() <= 8
    [e] = events
    assert e.event_type == "vision.vehicle.entered" and e.zone == "driveway"
    assert validate_event(e.to_dict()) == [] and violation(e.to_dict()) is None
    with pytest.raises(ConnectionError):
        cam.poll(at(7))  # end of file surfaces to the supervisor


def test_motion_detector_reports_movement_only(tmp_path):
    still = np.zeros((240, 320, 3), np.uint8)
    moving = []
    for i in range(15):
        f = still.copy()
        cv2.rectangle(f, (10 + i * 6, 130), (70 + i * 6, 200), (255, 255, 255), -1)
        moving.append(f)
    video(tmp_path / "m.avi", [still] * 15 + moving)
    cam = CameraAdapter("cam", "n", {"source": str(tmp_path / "m.avi"), "detector": "motion"})
    events = [e for i in range(30) for e in cam.poll(at(i))]
    assert events and {e.event_type for e in events} == {"vision.motion.detected"}
    assert all(violation(e.to_dict()) is None for e in events)
    assert min(e.timestamp for e in events) >= "2026-01-05T00:00:15"  # nothing during warm-up or the still part


@pytest.mark.skipif(not (os.environ.get("SW_TEST_MODEL") and os.environ.get("SW_TEST_IMAGE")),
                    reason="set SW_TEST_MODEL (yolox_nano.onnx) and SW_TEST_IMAGE (YOLOX assets/dog.jpg)")
def test_real_model_finds_the_dog_and_vehicles():
    found = YoloxDetector(os.environ["SW_TEST_MODEL"]).detect(cv2.imread(os.environ["SW_TEST_IMAGE"]))
    assert {(d.kind, d.category) for d in found} >= {("animal", "dog"), ("vehicle", "bicycle")}
    assert all(0 <= v <= 1 for d in found for v in d.box)


def _entry_time(step_s, **kw):
    """Seconds after the first sighting at which a steady car's arrival is reported."""
    tr = Tracker(parse_zones([DRIVE]), min_hits=3, max_age_s=5, **kw)
    for i in range(int(30 / step_s)):
        if tr.update([car(0.1)], at(i * step_s)):
            return i * step_s
    return None


def test_min_hits_spans_the_same_time_at_any_frame_rate():
    assert _entry_time(1.0) == 2.0  # the old behaviour: three frames a second apart
    for step in (0.5, 0.125, 0.04):  # 2, 8 and 25 frames a second
        assert 1.8 <= _entry_time(step) <= 2.0
    assert _entry_time(0.125, hit_period_s=0) == 0.25  # frames only, as before the span existed
    assert _entry_time(0.125, hit_period_s=2.0) >= 3.6


def test_zone_change_debounce_is_time_based_at_a_high_rate():
    road = {"name": "road", "polygon": [[0, 0], [1, 0], [1, 0.4], [0, 0.4]]}
    tr = Tracker(parse_zones([DRIVE, road]), min_hits=3, max_age_s=5)
    for i in range(40):  # into the driveway at 8 fps
        tr.update([car(0.1)], at(i / 8))
    moves, road_since = [], None
    for i in range(80):  # then drives up onto the road over a second, and stays
        t = 5.0 + i / 8
        y = max(0.35, 0.8 - 0.056 * i)
        if y < 0.4 and road_since is None:
            road_since = t
        for m in tr.update([car(0.1, y=y)], at(t)):
            moves.append((m.action, t))
    assert [a for a, _ in moves] == ["exited", "entered"]
    assert 1.8 <= moves[0][1] - road_since <= 2.1  # about two seconds, not three frames (0.25 s)


def test_motion_detector_learns_by_time_not_by_frame():
    from signalweave_adapter_vision.detector import MotionDetector

    def run(step_s, seconds):
        det = MotionDetector()
        rates = []
        for i in range(int(seconds / step_s) + 1):
            when = at(i * step_s)
            rates.append(det._learning_rate(when))
        return det, rates

    slow, r1 = run(1.0, 50)
    fast, r8 = run(0.125, 50)
    assert abs(slow._age - fast._age) < 1e-6  # both have seen 50 s
    assert r1[1] == 0.25 and abs(r1[10] - 1 / 22) < 1e-9  # MOG2's own 1 / (2n) at one frame a second
    assert abs((1 - (1 - r8[-1]) ** 8) - r1[-1]) < 0.1 * r1[-1]  # eight frames of the fast run, one of the slow


def test_motion_detector_warms_up_for_seconds_not_frames():
    from signalweave_adapter_vision.detector import MotionDetector

    frame = np.zeros((60, 80, 3), np.uint8)
    moved = frame.copy()
    moved[10:50, 10:50] = 255
    for step in (1.0, 0.125):
        det = MotionDetector()
        first = None
        for i in range(int(20 / step)):
            if det.detect(moved if i * step >= 12 else frame, when=at(i * step)) and first is None:
                first = i * step
        assert first is not None and 12 <= first <= 13, (step, first)
        det = MotionDetector()
        assert [det.detect(frame, when=at(i * step)) for i in range(int(9 / step))] == [[]] * int(9 / step)


def test_file_source_counts_frames_whatever_the_tick(tmp_path):
    """A file gets a frame a poll; the poll interval must not change warm-up or confirmation."""
    still = np.zeros((240, 320, 3), np.uint8)
    video(tmp_path / "s.avi", [still] * 12)
    for tick in (0.5, 5.0):
        cam = CameraAdapter("cam", "n", {"source": str(tmp_path / "s.avi"), "detector": "motion"})
        assert cam.tracker.min_span_s == 0
        for i in range(12):
            cam.poll(at(i * tick))
        assert cam._detector._age == 11  # one second of age per frame, as before timing existed
    live = CameraAdapter("cam", "n", {"source": 0, "detector": "motion"})
    assert live.tracker.hit_period_s == 1.0


# --- direction of a person crossing the frame (BACKLOG, real run 2026-12-16: 1 of 7 tracks had left/right) ---------
FRAME = {"name": "frame", "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]]}


def crossing(fps, speed, width=0.12, start=0.0, sign=1):
    """Transitions for a person whose box moves `speed` frame widths a second across the whole frame."""
    tr = Tracker(parse_zones([FRAME]), min_hits=3, max_age_s=5)
    out, n = [], int(1 / speed * fps)
    for i in range(n + 1):
        x = start + sign * speed * i / fps
        out += tr.update([Detection("person", (x, 0.4, x + width, 0.9), 0.9, None, None)], at(i / fps))
    return out + tr.update([], at(n / fps + 10))


@pytest.mark.parametrize("sign,want", [(1, "right"), (-1, "left")])
def test_a_person_crossing_at_a_workable_rate_is_reported_with_a_direction(sign, want):
    for fps, speed in ((8, 0.15), (8, 0.3), (4, 0.15)):  # 6.7 s, 3.3 s, 6.7 s to cross
        out = crossing(fps, speed, start=0.0 if sign > 0 else 0.88, sign=sign)
        assert [(t.action, t.direction) for t in out] == [("entered", want), ("exited", want)], (fps, speed)


def test_a_crossing_is_lost_not_called_stationary_when_boxes_stop_overlapping():
    # a step of more than a box width between detections gives IoU 0: every detection starts a new track, none
    # lives to `min_hits`, so no event at all (this is not where "stationary" comes from)
    assert crossing(2, 0.3) == [] and crossing(1, 0.15) == []
    # and a walk across in under about 1.8 s ends before the first track is confirmed (min_hits over the span)
    assert crossing(8, 0.8) == []


def test_a_clock_set_back_while_somebody_is_in_view_gives_no_negative_dwell():
    tr = Tracker(parse_zones([FRAME]), min_hits=2, max_age_s=5)
    box = [Detection("person", (0.4, 0.4, 0.5, 0.9), 0.9, None, None)]
    out = []
    for s in (0, 1, 2, -3600, -3599, -3598):
        out += tr.update(box, at(s))
    for s in range(1, 10):
        out += tr.update([], at(-3598 + s))
    entered, exited = out
    assert (entered.action, exited.action) == ("entered", "exited")
    assert exited.dwell_s is None and exited.at == at(-3598)  # not known after the step, never below 0


def test_a_clock_set_back_by_less_than_a_second_gives_no_negative_dwell():
    tr = Tracker(parse_zones([FRAME]), min_hits=1, max_age_s=5)
    box = [Detection("person", (0.4, 0.4, 0.5, 0.9), 0.9, None, None)]
    out = tr.update(box, at(10)) + tr.update(box, at(9.5))
    out += tr.update([], at(20))
    assert out[-1].action == "exited" and out[-1].dwell_s == 0.0


@pytest.mark.parametrize("protected", [None, [], ["private"]])
def test_clothing_requires_known_clear_view(protected):
    cam = CameraAdapter("cam", "n", {"source": "none.mp4", "zones": [
        {"name": "private", "polygon": _box(0, 0, 0.2, 0.4)}, {"name": "frame", "polygon": _box(0, 0, 1, 1)}]})
    if protected is not None:
        cam.protected_zones = frozenset(protected)
    boxes = [Detection("person", (0.1, 0.0, 0.9, 0.96), 0.9)]
    cam._detector = type("D", (), {"detect": lambda self, frame: boxes})()
    image = np.zeros((100, 100, 3), np.uint8)
    image[:52, :, 0], image[52:, :, 2] = 240, 240
    for i in range(8):
        cam._process(image, at(i))
    event, = cam._events
    assert event.event_type == "vision.person.entered"
    if protected == []:
        assert (event.metadata["upper_color"], event.metadata["lower_color"]) == ("blue", "red")
    else:
        assert "upper_color" not in event.metadata and "lower_color" not in event.metadata


def test_clothing_in_darkness():
    from signalweave_adapter_vision.detector import clothing_colors

    assert clothing_colors(np.zeros((80, 80, 3), np.uint8), (0, 0, 1, 1)) == ("unknown", "unknown")
