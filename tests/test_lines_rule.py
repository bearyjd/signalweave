"""When a track counts at a line (ADR-0038), on made-up boxes through the real tracker: nothing here says how well a
real camera counts. The table of made-up cases is `scripts/line_cases.py`; a small part of it runs here."""
from __future__ import annotations

import importlib.util
import math
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_adapter_vision import lines as rule
from signalweave_adapter_vision.detector import Detection
from signalweave_adapter_vision.lines import Counter, Line, _legs_may_be_gone, _Side, parse_lines
from signalweave_adapter_vision.tracker import Tracker
from signalweave_adapter_vision.zones import parse_zones

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)
LEVEL = Line("Gate", (0.1, 0.6), (0.9, 0.6))  # in: down, towards the camera
UPRIGHT = Line("Gate", (0.5, 0.1), (0.5, 0.95))  # in: to the left
SLANTED = Line("Gate", (0.2, 0.3), (0.8, 0.9))  # in: down and to the left
SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def rect(name, x0, x1, y0, y1):
    return parse_zones([{"name": name, "polygon": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]}])[0]


def tracker(*lines, hidden=(), guess=True, **kw):
    tr = Tracker(parse_zones([{"name": "frame", "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]]}]), **kw)
    tr.protected, tr.guess = frozenset(), guess
    tr.lines.lines, tr.lines.hidden = list(lines), list(hidden)
    return tr


def box(x, y, w=0.1, h=0.3):
    return x - w / 2, y - h, x + w / 2, y


def feed(tr, pictures):
    """[(seconds, [box, ...]), ...] -> [(line, way, seconds), ...]"""
    out = []
    for t, boxes in pictures:
        found = [b if isinstance(b, Detection) else Detection("person", b, 0.9) for b in boxes]
        out += [(m.zone, m.action.removeprefix("crossed_"), round((m.at - T0).total_seconds(), 3))
                for m in tr.update(found, T0 + timedelta(seconds=t)) if m.action.startswith("crossed_")]
    return out


def path(*stops, hz=8, size=(0.1, 0.3)):
    """Pictures of somebody who goes evenly from stop to stop (seconds, x, y)."""
    out, n = [], round(stops[-1][0] * hz)
    for k in range(n + 1):
        t = k / hz
        (ta, xa, ya), (tb, xb, yb) = next(p for p in zip(stops, stops[1:], strict=False) if p[0][0] <= t <= p[1][0])
        q = (t - ta) / (tb - ta)
        out.append((t, [box(xa + q * (xb - xa), ya + q * (yb - ya), *size)]))
    return out


GONE = [(100.0, [])]


def ways(line, *stops, hidden=(), **kw):
    return [way for _, way, _ in feed(tracker(line, hidden=hidden), path(*stops, **kw) + GONE)]


# -- which way ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("line, a, b", [
    (LEVEL, (0.5, 0.4), (0.5, 0.8)), (UPRIGHT, (0.8, 0.7), (0.2, 0.7)), (SLANTED, (0.7, 0.5), (0.3, 0.9))])
def test_in_is_on_the_right_hand_of_the_line_and_turning_it_round_swaps_both(line, a, b):
    turned = Line(line.name, line.end, line.start)
    there, back = ((0, *a), (4, *b)), ((0, *b), (4, *a))
    assert ways(line, *there) == ways(turned, *back) == ["in"]
    assert ways(line, *back) == ways(turned, *there) == ["out"]


def test_a_mirrored_picture_gives_mirrored_counts():
    r = random.Random(4)
    for _ in range(60):
        points = [(r.random(), r.random()) for _ in range(2)]
        if math.dist(*points) < 0.1:
            continue
        stops = [(t * 2.5, r.uniform(0.1, 0.9), r.uniform(0.35, 0.95)) for t in range(6)]
        got = feed(tracker(Line("Gate", *points)), path(*stops) + GONE)
        other = feed(tracker(Line("Gate", *((1 - x, y) for x, y in points))),
                     path(*((t, 1 - x, y) for t, x, y in stops)) + GONE)
        assert [(way, t) for _, way, t in got] == [({"in": "out", "out": "in"}[way], t) for _, way, t in other]


def test_the_time_is_that_of_the_step_over_the_line_and_not_of_the_word():
    tr, pictures = tracker(LEVEL), path((0, 0.5, 0.41), (4, 0.5, 0.81), (5, 0.5, 0.81))
    told = [(t, feed(tr, [(t, boxes)])) for t, boxes in pictures]
    (when, [(_, way, at)]), = [x for x in told if x[1]]
    assert way == "in" and at == 2.0 and when > at + 1.8  # it is on the line at 1.9


def test_each_line_counts_for_itself():
    near = Line("Near", (0.1, 0.75), (0.9, 0.75))
    got = feed(tracker(LEVEL, near), path((0, 0.5, 0.35), (8, 0.5, 0.95), (16, 0.5, 0.35)) + GONE)
    assert [(line, way) for line, way, _ in got] == [("Gate", "in"), ("Near", "in"), ("Near", "out"), ("Gate", "out")]


# -- settled, or not ---------------------------------------------------------------------------------------------------
def test_who_turns_back_on_the_line_or_a_step_beyond_it_is_not_counted():
    for far in (0.6, 0.62, 0.64):
        assert ways(LEVEL, (0, 0.5, 0.4), (3, 0.5, far), (6, 0.5, 0.4)) == []


def test_each_passage_counts_also_of_the_same_visit():
    assert ways(LEVEL, (0, 0.5, 0.4), (2, 0.5, 0.8), (5, 0.5, 0.8), (7, 0.5, 0.4), (10, 0.5, 0.4),
                (12, 0.5, 0.8), (15, 0.5, 0.8)) == ["in", "out", "in"]


def _beyond(seconds, hz=100, **kw):
    """Clear on the far side from one moment for exactly `seconds`, then back. The step there is one of 0.12."""
    pictures = [(k / 8, [box(0.5, 0.54)]) for k in range(17)]
    n = round(seconds * hz)
    steps = sorted({0, n, *range(0, n, 12)})
    pictures += [(2.1 + k / hz, [box(0.5, 0.66)]) for k in steps]
    pictures += [(2.2 + seconds + k / 8, [box(0.5, 0.54)]) for k in range(30)]
    return feed(tracker(LEVEL, **kw), pictures)


def test_the_other_side_takes_as_long_as_a_zone_does():
    assert _beyond(1.79) == []
    assert _beyond(1.8)[0] == ("Gate", "in", 2.1)


def test_and_as_many_sightings():
    def seen(times):
        before = [(k / 4, [box(0.5, 0.54)]) for k in range(9)]
        return feed(tracker(LEVEL), before + [(t, [box(0.5, 0.66)]) for t in times] + [(6, [box(0.5, 0.54)])])
    assert seen((2.5, 5)) == [] and seen((2.5, 3.5, 5)) == [("Gate", "in", 2.5)]


def test_the_first_side_takes_three_clear_sightings():
    for before, want in ((2, []), (3, ["in"])):
        pictures = [(k / 8, [box(0.5, 0.52)]) for k in range(before)]
        pictures += [(before / 8 + k / 8, [box(0.5, 0.68)]) for k in range(20)]
        assert [way for _, way, _ in feed(tracker(LEVEL), pictures)] == want


def test_near_the_line_is_on_neither_side():
    """The band is 0.15 of the height of the box here: 0.045."""
    for y, want in ((0.644, []), (0.646, ["in"])):
        assert ways(LEVEL, (0, 0.5, 0.45), (1, 0.5, 0.45), (3, 0.5, y), (6, 0.5, y)) == want
    line = Line("Gate", (0.5, 0.1), (0.5, 0.9))
    assert line.band(box(0.5, 0.5, 0.2, 0.4)) == pytest.approx(0.03) and LEVEL.band(box(0.5, 0.5)) == pytest.approx(
        0.045)
    assert LEVEL.band(box(0.5, 0.9, 0.5, 0.9)) == 0.08 and LEVEL.band(box(0.5, 0.5, 0.01, 0.01)) == 0.01
    assert SLANTED.band(box(0.5, 0.5, 0.2, 0.4)) == pytest.approx(0.15 * 0.6 / math.sqrt(2))


def test_a_sighting_on_the_line_starts_the_other_side_anew():
    pictures = [(k / 8, [box(0.5, 0.5)]) for k in range(8)]
    pictures += [(1 + k / 8, [box(0.5, 0.66 if k % 8 else 0.61)]) for k in range(33)]
    assert feed(tracker(LEVEL), pictures) == []


def test_ten_minutes_on_the_line_count_nothing():
    r = random.Random(1)
    pictures = [(k / 8, [box(0.5, 0.45 + min(k, 40) / 40 * 0.15 + r.gauss(0, 0.012))]) for k in range(4800)]
    pictures += [(600 + k / 8, [box(0.5, 0.6 - k / 200)]) for k in range(30)]
    assert feed(tracker(LEVEL), pictures + GONE_LATE) == []


GONE_LATE = [(700.0, [])]


def test_who_leaves_quickly_counts_with_one_clear_sighting():
    pictures = path((0, 0.5, 0.4), (2, 0.5, 0.6)) + [(2.125, [box(0.5, 0.66)])]
    tr = tracker(LEVEL)
    assert feed(tr, pictures) == [] and feed(tr, [(7.2, [])]) == [("Gate", "in", 2.125)]
    assert feed(tracker(LEVEL), pictures[:-1] + [(2.125, [box(0.5, 0.63)]), (7.2, [])]) == []


def test_a_track_that_was_never_confirmed_counts_nothing():
    pictures = [(k / 8, [box(0.5, 0.52)]) for k in range(4)] + [(4 / 8, [box(0.5, 0.68)])]
    assert feed(tracker(LEVEL), pictures + GONE) == []
    # 1.8 s in all make it one
    assert feed(tracker(LEVEL), [(2 * t, b) for t, b in pictures] + [(1.85, [box(0.5, 0.68)])] + GONE) == [
        ("Gate", "in", 1.0)]


def test_a_file_counts_pictures_and_not_seconds():
    pictures = [(k / 100, [box(0.5, 0.5 if k < 5 else 0.7)]) for k in range(8)]
    assert feed(tracker(LEVEL, hit_period_s=0), pictures) == [("Gate", "in", 0.05)]
    assert feed(tracker(LEVEL), pictures) == []


# -- where it goes through ---------------------------------------------------------------------------------------------
def test_who_walks_round_the_end_is_not_counted_and_the_ends_belong_to_the_line():
    line = Line("Gate", (0.3, 0.6), (0.7, 0.6))
    for x, want in ((0.299, []), (0.3, ["in"]), (0.7, ["in"]), (0.701, [])):
        assert ways(line, (0, x, 0.4), (4, x, 0.8)) == want


def test_a_step_across_goes_through_where_it_meets_the_line():
    line = Line("Gate", (0.3, 0.6), (0.7, 0.6))
    for a, b, want in (((0.6, 0.5), (0.9, 0.7), False), ((0.5, 0.5), (0.8, 0.7), True), ((0.9, 0.7), (0.6, 0.5), False),
                       ((0.2, 0.5), (0.35, 0.7), False), ((0.25, 0.5), (0.45, 0.7), True),
                       ((0.65, 0.58), (0.9, 0.9), True), ((0.65, 0.3), (0.9, 0.62), False)):
        assert line.between(a, b) is want, (a, b)
        turned = Line("Gate", *(((y, x)) for x, y in (line.start, line.end)))
        assert turned.between(a[::-1], b[::-1]) is want


def test_the_last_step_over_it_decides():
    """Goes through it, comes back round the end within a second, and passes on the outside: and the other way round."""
    line = Line("Gate", (0.3, 0.6), (0.7, 0.6))
    outside_last = [(0, 0.65, 0.5), (1, 0.65, 0.5), (1.5, 0.65, 0.65), (2, 0.65, 0.55), (2.5, 0.75, 0.55),
                    (3, 0.75, 0.7), (6, 0.75, 0.7)]
    inside_last = [(0, 0.75, 0.5), (1, 0.75, 0.5), (1.5, 0.75, 0.65), (2, 0.75, 0.55), (2.5, 0.65, 0.55),
                   (3, 0.65, 0.7), (6, 0.65, 0.7)]
    assert ways(line, *outside_last) == [] and ways(line, *inside_last) == ["in"]


def test_once_settled_beyond_the_end_the_way_back_through_it_counts():
    line = Line("Gate", (0.3, 0.6), (0.7, 0.6))
    assert ways(line, (0, 0.8, 0.45), (2, 0.8, 0.75), (5, 0.8, 0.75), (6, 0.5, 0.75), (8, 0.5, 0.45),
                (11, 0.5, 0.45)) == ["out"]


def test_a_step_over_it_before_the_first_side_is_known_is_no_passage():
    pictures = [(0, [box(0.5, 0.5)]), (0.125, [box(0.5, 0.66)])]
    pictures += [(0.25 + k / 8, [box(0.5, 0.66)]) for k in range(16)]
    assert feed(tracker(LEVEL), pictures + GONE) == []
    # nor is it kept for a later passage round the end
    line = Line("Gate", (0.3, 0.6), (0.7, 0.6))
    later = pictures + [(2.25 + k / 8, [box(0.5 + k * 0.025, 0.66)]) for k in range(13)]
    later += [(3.9 + k / 8, [box(0.8, 0.66 - min(k, 4) * 0.04)]) for k in range(20)]
    assert feed(tracker(line), later + GONE) == []


# -- not seen, and legs ------------------------------------------------------------------------------------------------
def _without(pictures, a, b):
    return [(t, [] if a <= t < b else boxes) for t, boxes in pictures]


def test_not_seen_for_a_while_counts_by_the_straight_step():
    slow = path((0, 0.5, 0.5), (8, 0.5, 0.74))
    assert feed(tracker(LEVEL), _without(slow, 2.2, 5.2) + GONE) == [("Gate", "in", 5.25)]
    assert feed(tracker(LEVEL), _without(slow, 1.2, 7.2) + GONE) == []  # for longer than the tracker waits


def test_as_long_as_the_tracker_waits_is_not_too_long():
    slow = path((0, 0.5, 0.5), (8, 0.5, 0.74))
    for wait, want in ((3.0, 1), (2.9, 0)):
        assert len(feed(tracker(LEVEL, max_age_s=wait), _without(slow, 2.25, 5.125) + GONE)) == want


def test_feet_below_the_picture_are_no_sighting():
    line = Line("Gate", (0.1, 0.85), (0.9, 0.85))
    pictures = path((0, 0.5, 0.6), (3, 0.5, 0.84)) + [(3.1 + k / 8, [(0.45, 0.6, 0.55, 1.0)]) for k in range(20)]
    assert feed(tracker(line), pictures + GONE) == []
    # neither does what comes after it lean on what was before, if that was long ago
    late = [(t, b) for t, b in path((0, 0.5, 0.6), (6, 0.5, 0.92)) if t <= 3 or t > 5.5]
    cut = [(3.1 + k / 8, [(0.45, 0.6, 0.55, 1.0)]) for k in range(19)]
    assert len(feed(tracker(line), sorted(late + cut) + GONE)) == 1
    longer = [(t + (3 if t > 5.5 else 0), b) for t, b in late] + [(3.1 + k / 8, [(0.45, 0.6, 0.55, 1.0)])
                                                                 for k in range(43)]
    assert feed(tracker(line), sorted(longer) + GONE) == []


def test_legs_that_come_into_sight_or_go_out_of_it_are_no_passage():
    """Stands beyond the line. While a car hides the legs, the lower edge of the box is on this side of it."""
    whole, half = box(0.5, 0.7, 0.1, 0.4), (0.45, 0.3, 0.55, 0.5)
    stands = [(k / 8, [half if 24 <= k < 56 else whole]) for k in range(96)]
    assert feed(tracker(LEVEL), stands + GONE) == []
    appears = [(k / 8, [half if k < 24 else whole]) for k in range(56)]
    assert feed(tracker(LEVEL), appears + GONE) == []


def test_legs_do_not_matter_to_a_line_beside_the_box():
    turned = [(t, [b if t < 2 else (b[0], b[1], b[2], b[1] + 0.2) for b in boxes])
              for t, boxes in path((0, 0.3, 0.8), (4, 0.7, 0.8), size=(0.1, 0.4))]
    assert [w for _, w, _ in feed(tracker(UPRIGHT), turned + GONE)] == ["out"]


def test_legs_at_a_slanted_line():
    was = (0.45, 0.35, 0.55, 0.75)
    assert SLANTED.beside((0.5, 0.75)) > 0 > SLANTED.beside((0.5, 0.55))
    assert rule._only_legs(SLANTED, was, (0.45, 0.35, 0.55, 0.55))
    assert not rule._only_legs(SLANTED, was, (0.65, 0.35, 0.75, 0.55))  # it moved to the side as well
    assert rule._only_legs(LEVEL, (0, 0.25, 1, 0.5), (0, 0.25, 1, 0.65))
    line = Line("Gate", (0.1, 0.65), (0.9, 0.65))
    assert rule._only_legs(line, (0, 0.25, 1, 0.75), (0, 0.25, 1, 0.625)), "a quarter is enough"


def test_a_box_that_grows_both_ways_came_nearer():
    was = (0.45, 0.35, 0.55, 0.55)  # 0.1 x 0.2
    for wide, high, want in ((0.1, 0.4, True), (0.12, 0.4, True), (0.17, 0.4, False), (0.2, 0.4, False),
                             (0.1, 0.26, False), (0.3, 0.4, False)):
        assert rule._only_legs(LEVEL, was, (0.5 - wide / 2, 0.35, 0.5 + wide / 2, 0.35 + high)) is want, (wide, high)
        # and the way back
        assert rule._only_legs(LEVEL, (0.5 - wide / 2, 0.35, 0.5 + wide / 2, 0.35 + high), was) is want, (wide, high)
    for flat in ((0.45, 0.7, 0.55, 0.7), (0.5, 0.35, 0.5, 0.7)):
        assert rule._only_legs(LEVEL, was, flat) is rule._only_legs(LEVEL, flat, was) is False


def test_a_change_of_the_height_or_of_the_shape_alone_is_no_sign_of_legs():
    was = (0.45, 0.2, 0.55, 0.5)
    narrow = (0.47, 0.35, 0.53, 0.65)  # as high as before, but something covers one side
    assert not rule._only_legs(LEVEL, was, narrow) and not rule._only_legs(LEVEL, narrow, was)
    was, near = (0.45, 0.35, 0.55, 0.55), (0.43, 0.3, 0.57, 0.65)  # much higher, and nearly as much wider
    assert not rule._only_legs(LEVEL, was, near) and not rule._only_legs(LEVEL, near, was)


def test_the_old_side_is_that_of_the_middle_of_the_old_box():
    assert SLANTED.beside((0.7, 0.75)) < 0 < SLANTED.beside((0.7, 0.95))
    assert rule._only_legs(SLANTED, (0.65, 0.4, 0.75, 0.75), (0.65, 0.4, 0.75, 0.95))


def test_the_mean_of_a_box_goes_by_a_third_of_the_way_or_a_little_less():
    assert rule._mixed(None, (0, 0, 1, 1)) == (0, 0, 1, 1)
    assert rule._mixed((0, 0, 1, 1), (1, 0.5, 0, 1)) == pytest.approx((0.3, 0.15, 0.7, 1))


def legs(slow, hz, r=None, shake=0.0):
    """Stands beyond the line [[.1,.7],[.9,.7]]. The lower edge of the box rises from .8 to .6 from 4 s on, and comes
    back from 9 s on, each within `slow` seconds."""
    out = []
    for k in range(14 * hz):
        t = k / hz
        low = 0.8 - 0.2 * max(0.0, min(1.0, (t - 4) / slow, (9 + slow - t) / slow))
        b = (0.45, 0.4, 0.55, low)
        out.append((t, [tuple(v + r.gauss(0, shake) * s for v, s in zip(b, (0.1, low - 0.4) * 2, strict=True)) if r
                        else b]))
    return out


@pytest.mark.parametrize("slow", [0.25, 0.5, 1, 2, 3])
@pytest.mark.parametrize("hz", [5, 8])
def test_legs_that_go_out_of_sight_little_by_little_are_no_passage(slow, hz):
    line = Line("Gate", (0.1, 0.7), (0.9, 0.7))
    r = random.Random(3)
    for seen in (legs(slow, hz), *(legs(slow, hz, r, 0.02) for _ in range(5))):
        assert feed(tracker(line), seen + GONE) == []
        gone = [p for p in seen if p[0] < 8.5]  # and it is not seen again
        assert feed(tracker(line), gone + GONE) == []


GATE_7 = Line("Gate", (0.1, 0.7), (0.9, 0.7))


def narrower(within, shorter, width, hz=8, start=0.0, back=9):
    """Stands still beyond the line. From 4 s on the legs go, and with them part of the width. They come back at 9 s."""
    out = []
    for k in range(13 * hz):
        t = k / hz + start
        gone = max(0.0, min(1.0, (t - 4) / within, (back - t) / within))
        w = 0.12 * (1 - (1 - width) * gone)
        out.append((t, [(0.5 - w / 2, 0.38, 0.5 + w / 2, 0.78 - 0.4 * shorter * gone)]))
    return out


@pytest.mark.parametrize("shorter, width", [(0.5, 0.8), (0.5, 0.65), (0.4, 0.8), (0.4, 0.65)])
@pytest.mark.parametrize("start", [0.0, 0.04, 0.08])
def test_legs_that_go_at_once_take_the_stride_with_them(shorter, width, start):
    """Also if one picture was taken in between, when only some of the leg was gone."""
    seen = narrower(0.1, shorter, width, start=start)
    assert feed(tracker(GATE_7), seen + GONE) == []
    assert feed(tracker(GATE_7), [p for p in seen if p[0] < 8.5] + GONE) == []


@pytest.mark.parametrize("shorter, width", [(0.5, 0.8), (0.5, 0.65), (0.4, 0.8)])
@pytest.mark.parametrize("hz", [5, 8])
def test_a_box_that_lost_its_legs_little_by_little_and_got_narrower_waits_for_them(shorter, width, hz):
    assert feed(tracker(GATE_7), narrower(1, shorter, width, hz) + GONE) == []


def shorter_box(shorter, width):
    w = 0.12 * width
    return [(0.5 - w / 2, 0.38, 0.5 + w / 2, 0.78 - 0.4 * shorter)]


@pytest.mark.parametrize("gap, told", [(0.5, []), (0.6, ["out"])])
def test_two_sightings_half_a_second_apart_are_compared_by_height_alone(gap, told):
    stands = [(k / 8, shorter_box(0, 1)) for k in range(25)]
    gone = [(3 + gap + k / 8, shorter_box(0.4, 0.65)) for k in range(25)]
    assert [w for _, w, _ in feed(tracker(GATE_7), stands + gone + GONE)] == told


@pytest.mark.parametrize("gap, told", [(0.3, []), (0.4, ["out"])])
def test_the_sightings_of_the_last_third_of_a_second_are_compared_too(gap, told):
    """Neither of the two steps is a quarter of the height, and the first one is over the line already."""
    stands = [(k / 8, shorter_box(0, 1)) for k in range(25)]
    half = [(3 + gap / 2, shorter_box(0.225, 0.8))]
    gone = [(3 + gap + k / 8, shorter_box(0.4, 0.65)) for k in range(25)]
    assert [w for _, w, _ in feed(tracker(GATE_7), stands + half + gone + GONE)] == told


def comes(t):
    h = 0.15 + 0.45 * t / 4
    return 0.5 - h / 6, 0.35, 0.5 + h / 6, 0.35 + h


@pytest.mark.parametrize("dropped", [(17,), (18,), (20,), (17, 21)])
def test_legs_that_are_missing_in_single_pictures_do_not_wipe_out_the_step(dropped):
    """The feet go over the line at picture 15. The legs go out of sight and come back: the time is that of the step."""
    pictures = [(k / 8, [comes(k / 8)]) for k in range(32)]
    (_, way, at), = feed(tracker(GATE_7), pictures + GONE)
    for k in dropped:
        x1, y1, x2, y2 = pictures[k][1][0]
        pictures[k] = (k / 8, [(x1, y1, x2, y1 + 0.5 * (y2 - y1))])
        assert y1 + 0.5 * (y2 - y1) < 0.7 < y2
    assert feed(tracker(GATE_7), pictures + GONE) == [("Gate", way, at)] and way == "in"


def test_a_step_back_ends_what_was_under_way():
    """Over the line for 1 s and back. Long after it the legs go out of sight: that is no passage."""
    def feet(t):
        return 0.8 if t < 1 or t >= 2.5 else 0.66
    pictures = []
    for k in range(80):
        t = k / 8
        w, up = (0.039, 0.18) if t > 6 else (0.06, 0)
        pictures.append((t, [(0.5 - w, feet(t) - 0.4, 0.5 + w, feet(t) - up)]))
    assert feed(tracker(GATE_7), pictures + GONE) == []


def test_a_step_does_not_stay_for_as_long_as_the_person():
    """Over the line for a moment, and at the step back only the upper half is found, so that it looks like legs. Ten
    minutes later the legs go out of sight, and the track ends."""
    def feet(t):
        return 0.8 - 0.14 * max(0.0, min(1.0, (t - 2) / 0.6, (3.8 - t) / 0.6))
    pictures = []
    for k in range(608 * 8):
        t = k / 8
        y = feet(t)
        box = (0.461, 0.4, 0.539, 0.6) if t >= 600 else (0.44, y - 0.4, 0.56, y - (0.2 if 3.3 <= t <= 3.75 else 0))
        pictures.append((t, [box]))
    assert feed(tracker(GATE_7), pictures + [(668, [])]) == []


@pytest.mark.parametrize("home, kept", [(1, True), (2, True), (3, False)])
def test_three_clear_sightings_in_a_row_on_the_old_side_end_a_step(home, kept):
    """At .69 the foot is in the band: what is in a row begins anew there."""
    def told(*feet):
        c = Counter([GATE_7], min_hits=3, min_span_s=1.8, max_age_s=2)
        side, now = _Side(settled=False, through=T0), T0
        for y in feet:
            now += timedelta(seconds=0.125)
            c._settles(side, GATE_7.beside((0.5, y)), 0.03, (0.4, y - 0.3, 0.6, y), now)
        return side.through == T0
    assert told(*[0.6] * home) is kept
    assert told(*[0.6] * home, 0.69, *[0.6] * 2) is kept
    assert told(*[0.6] * home, 0.8, *[0.6] * 2) is kept


def test_only_a_box_that_lost_a_quarter_of_its_height_waits_for_legs():
    was, = shorter_box(0, 1)
    assert _legs_may_be_gone(GATE_7, was, *shorter_box(0.3, 0.9))
    assert not _legs_may_be_gone(GATE_7, was, *shorter_box(0.22, 1))  # not by a quarter
    assert not _legs_may_be_gone(GATE_7, was, *shorter_box(0.3, 0.7))  # it kept its shape
    flat, thin = (0.4, 0.5, 0.6, 0.5), (0.5, 0.4, 0.5, 0.6)
    for empty in (flat, thin):
        assert not _legs_may_be_gone(GATE_7, empty, was) and not _legs_may_be_gone(GATE_7, was, empty)


def test_who_goes_away_and_turns_is_told_when_the_track_ends_or_the_height_is_back():
    """It looks like legs that are going, so the word waits. The time is that of the step."""
    pictures = []
    for k in range(80):
        h = 0.6 - 0.45 * min(1, k / 32)
        w = h / 3 * (1 + 0.22 * max(0, min(1, (k - 12) / 4)))
        pictures.append((k / 8, [(0.5 - w / 2, 0.35, 0.5 + w / 2, 0.35 + h)]))
    tr = tracker(GATE_7)
    assert feed(tr, pictures) == []
    (_, way, at), = feed(tr, GONE)
    assert way == "out" and 2.1 < at < 2.4
    x1, _, x2, y2 = pictures[-1][1][0]
    tall = [(10 + k / 8, [(x1, 0.35 - 0.33 * min(1, k / 24), x2, y2)]) for k in range(40)]
    assert feed(tracker(GATE_7), pictures + tall) == [("Gate", "out", at)]


def test_goes_away_with_one_shape_is_told_at_once():
    tr, pictures = tracker(GATE_7), []
    for k in range(48):
        h = 0.6 - 0.45 * min(1, k / 32)
        pictures.append((k / 8, [(0.5 - h / 6, 0.35, 0.5 + h / 6, 0.35 + h)]))
    assert [w for _, w, _ in feed(tr, pictures)] == ["out"]


@pytest.mark.parametrize("gap", [0, 1, 2])
def test_who_comes_nearer_grows_both_ways_and_is_a_passage(gap):
    """The head stays at one height in the picture. Also when nobody is seen at the line for a moment."""
    line = Line("Gate", (0.1, 0.7), (0.9, 0.7))
    pictures = []
    for k in range(33):
        h = 0.15 + 0.45 * k / 32
        pictures.append((k / 8, [] if 1.8 <= k / 8 < 1.8 + gap else [(0.5 - h / 6, 0.35, 0.5 + h / 6, 0.35 + h)]))
    assert [w for _, w, _ in feed(tracker(line), pictures + GONE)] == ["in"]
    if gap < 2:  # the way back ends too soon after a gap of two seconds: only a head was left to follow
        back = [(4 - t, b) for t, b in reversed(pictures)]
        assert [w for _, w, _ in feed(tracker(line), back + GONE)] == ["out"]


def test_a_box_that_goes_on_and_only_grows_a_little_is_a_passage():
    line = Line("Gate", (0.1, 0.57), (0.9, 0.57))
    for much, want in ((0.24, ["in"]), (0.26, [])):
        h = 0.3 / (1 - much)
        pictures = [(k / 8, [(0.45, 0.2, 0.55, 0.5)]) for k in range(16)]
        pictures += [(2 + k / 8, [(0.45, 0.25, 0.55, 0.25 + h)]) for k in range(24)]
        assert [w for _, w, _ in feed(tracker(line), pictures + GONE)] == want


# -- what is counted ---------------------------------------------------------------------------------------------------
def test_people_vehicles_and_animals_count_and_nothing_else():
    for kind in ("person", "vehicle", "animal", "package", "motion"):
        pictures = [(t, [Detection(kind, b, 0.9) for b in boxes]) for t, boxes in path((0, .5, .4), (4, .5, .8))]
        assert len(feed(tracker(LEVEL), pictures + GONE)) == (kind in ("person", "vehicle", "animal"))


def test_without_a_line_the_tracker_keeps_nothing():
    tr = tracker()
    feed(tr, path((0, 0.5, 0.4), (4, 0.5, 0.8)))
    assert tr.tracks and all(t.walk is None for t in tr.tracks)


def test_a_line_that_is_changed_starts_anew_and_the_others_do_not():
    other = Line("Other", (0.1, 0.62), (0.9, 0.62))
    tr, pictures = tracker(LEVEL, other), path((0, 0.5, 0.4), (4, 0.5, 0.8))
    feed(tr, pictures[:16])
    tr.lines.lines = [Line("Gate", (0.1, 0.6), (0.9, 0.601)), other]
    assert [name for name, *_ in feed(tr, pictures[16:] + GONE)] == ["Other"]
    tr = tracker(LEVEL)
    feed(tr, pictures[:-8])
    tr.lines.lines = []
    assert feed(tr, GONE) == []


# -- the clock ---------------------------------------------------------------------------------------------------------
def test_a_clock_that_steps_back_loses_no_passage_and_makes_none():
    pictures = path((0, 0.5, 0.41), (4, 0.5, 0.81), (7, 0.5, 0.81))  # it goes over the line at 2.0
    line = Line("Gate", (0.1, 0.6), (0.4, 0.6))
    for back in (0.7, 30):  # under a second is taken for no step
        for at in (1.0, 2.5, 3.0):
            stepped = [(t if t < at else t - back, b) for t, b in pictures]
            (_, way, when), = feed(tracker(LEVEL), stepped + GONE)
            assert way == "in" and when == {(0.7, 1.0): 1.3, (30, 1.0): -28, (0.7, 2.5): 2.0, (0.7, 3.0): 2.0}.get(
                (back, at), at - back)
            assert feed(tracker(line), stepped + GONE) == [], "round the end: the clock makes no passage of it"
        # seen beyond it twice after the step, and gone back: not long enough, whatever the clock says
        short = [(k / 8, [box(0.5, 0.54)]) for k in range(16)] + [(2 + k / 8, [box(0.5, 0.66)]) for k in range(3)]
        short += [(2.25 + k / 8 - back, [box(0.5, 0.66 if k < 2 else 0.54)]) for k in range(22)]
        assert feed(tracker(LEVEL), short + GONE) == []
    stands = [(t if t < 3 else t - 2, [box(0.5, 0.66)]) for t, _ in pictures]
    assert feed(tracker(LEVEL), stands + GONE) == []


# -- joins and splits of the tracker (ADR-0036) ------------------------------------------------------------------------
def test_a_track_that_is_joined_again_counts_once_with_the_time_of_the_step():
    """Fast and sideways: after a gap nothing but the speed says that it is the same one, and the tracker waits before
    it believes that. The step over the line is one that it holds back."""
    pictures = path((0, 0.05, 0.8), (3, 0.95, 0.8), hz=8, size=(0.1, 0.4))
    for a in (0.9, 1.0, 1.1, 1.25, 1.4):
        tr, guessed = tracker(UPRIGHT), False
        out = []
        for picture in _without(pictures, a, a + 0.6):
            out += feed(tr, [picture])
            guessed = guessed or any(t.after for t in tr.tracks)
        out += feed(tr, GONE)
        assert guessed and [way for _, way, _ in out] == ["out"], (a, out)
        assert out[0][2] == min(t for t, b in _without(pictures, a, a + 0.6) if b and (b[0][0] + b[0][2]) / 2 > 0.5)


def test_what_is_held_back_is_told_when_the_guess_is_ended():
    pictures = _without(path((0, 0.05, 0.8), (3, 0.95, 0.8), size=(0.1, 0.4)), 1.2, 1.8)
    tr, out = tracker(UPRIGHT), []
    for picture in pictures:
        out += feed(tr, [picture])
        if any(t.after for t in tr.tracks):
            tr.settle()
    assert len(out + feed(tr, GONE)) <= 1


def test_a_door_beside_the_line_makes_no_passage_of_two_people():
    """One goes in at a door on the line, another comes out and goes back: nobody passed it."""
    in_, out = path((0, 0.1, 0.8), (2, 0.48, 0.8)), path((0, 0.48, 0.8), (2, 0.1, 0.8))
    for wait in (0.5, 1, 2, 4):
        assert feed(tracker(UPRIGHT), in_ + [(2 + wait + t, b) for t, b in out] + GONE) == []


def test_after_a_fault_the_count_goes_on(monkeypatch):
    tr, pictures = tracker(LEVEL), path((0, 0.5, 0.4), (4, 0.5, 0.8))
    feed(tr, pictures[:10])
    monkeypatch.setattr(tr, "_pairs", lambda *a: 1 / 0)
    assert feed(tr, pictures[10:11]) == [] and tr.tracks == []
    monkeypatch.undo()
    assert feed(tr, [(t + 9, b) for t, b in pictures] + GONE) == [("Gate", "in", 11.0)]


# -- hidden places -----------------------------------------------------------------------------------------------------
HIDDEN = rect("Private", 0.0, 1.0, 0.1, 0.4)


def test_nobody_counts_while_it_is_not_known_what_is_hidden():
    tr = tracker(LEVEL)
    tr.lines.hidden = None
    assert feed(tr, path((0, 0.5, 0.4), (4, 0.5, 0.8)) + GONE) == []


def test_who_comes_from_a_hidden_place_counts_once_clear_of_it_and_who_goes_there_after_1_8_s():
    assert ways(LEVEL, (0, 0.5, 0.35), (6, 0.5, 0.8), hidden=[HIDDEN]) == ["in"]
    assert ways(LEVEL, (0, 0.5, 0.8), (3, 0.5, 0.35), hidden=[HIDDEN]) == []
    assert ways(LEVEL, (0, 0.5, 0.8), (3, 0.5, 0.35)) == ["out"]


@pytest.mark.parametrize("place, stops", [
    (rect("P", 0, 1, 0.55, 0.65), ((0, 0.5, 0.4), (5, 0.5, 0.9))),  # on the line
    (rect("P", 0, 1, 0.7, 1), ((0, 0.5, 0.4), (5, 0.5, 0.9))),  # just beyond it: a passage into it
    (rect("P", 0, 1, 0.9, 1), ((0, 0.5, 0.4), (3, 0.5, 0.75), (9, 0.5, 0.75))),  # further down: feet may be there
])
def test_a_passage_into_or_through_a_hidden_place_does_not_count(place, stops):
    assert ways(LEVEL, *stops) == ["in"] and ways(LEVEL, *stops, hidden=[place]) == []


def test_feet_below_the_picture_may_be_in_a_hidden_place_too():
    """For a while the lower edge is out of the picture, and where that begins the place is. What was seen before it
    must be forgotten there, not kept for the time after it."""
    line, place = Line("Gate", (0.5, 0.1), (0.5, 1.0)), rect("P", 0.36, 0.64, 0.95, 1)
    pictures = []
    for k in range(49):
        x = 0.2 + 0.1 * k / 8
        low = 1.05 if 0.29 <= x <= 0.71 else 0.93
        pictures.append((k / 8, [(x - 0.05, low - 0.4, x + 0.05, min(1.0, low))]))
    assert [w for _, w, _ in feed(tracker(line), pictures + GONE)] == ["out"]
    assert feed(tracker(line, hidden=[place]), pictures + GONE) == []


def test_a_shadow_below_a_hidden_place_is_not_a_foot():
    """The feet stay in the place. The box ends a fifth of the height below them, where nothing is hidden."""
    place, line = rect("P", 0, 1, 0.604, 0.902), Line("Gate", (0.26, 0.97), (0.13, 0.69))
    pictures = []
    for k in range(81):
        x = 0.1 + 0.3 * min(k, 80 - k) / 40
        pictures.append((k / 8, [(x - 0.05, 0.58, x + 0.05, 0.94)]))  # 0.3 high, and 0.06 of shadow
    assert len(feed(tracker(line), pictures + GONE)) == 2 and feed(tracker(line, hidden=[place]), pictures + GONE) == []


def test_a_step_over_a_thin_hidden_place_does_not_count():
    thin = rect("P", 0.0, 1.0, 0.598, 0.6)
    steps = [(k / 8, [box(0.5, 0.54)]) for k in range(16)] + [(2 + k / 8, [box(0.5, 0.68)]) for k in range(24)]
    assert len(feed(tracker(LEVEL), steps + GONE)) == 1 and feed(tracker(LEVEL, hidden=[thin]), steps + GONE) == []


def test_a_hidden_place_elsewhere_changes_nothing():
    for place in (rect("P", 0.0, 0.3, 0.0, 1.0), rect("P", 0.0, 1.0, 0.0, 0.2), rect("P", 0.6, 1.0, 0.5, 1.0)):
        assert ways(LEVEL, (0, 0.5, 0.4), (4, 0.5, 0.8), hidden=[place]) == ["in"]


def test_a_step_across_a_narrow_hidden_place_does_not_count():
    """Neither sighting may be in it, but the way between them leads through it: somebody small and fast."""
    pillar, line = rect("P", 0.513, 0.517, 0.0, 1.0), Line("Gate", (0.45, 0.1), (0.45, 0.95))
    xs = [0.1, 0.13, 0.16, 0.19, 0.23, 0.28, 0.34, 0.41, 0.48, 0.55, 0.62, 0.69, 0.76, 0.83, 0.9, 0.95]
    xs += [0.96] * 3
    steps = [(k / 8, [box(x, 0.8, 0.05)]) for k, x in enumerate(xs)]
    assert not any(rule.maybe_in([pillar], b) for _, boxes in steps for b in boxes)
    assert len(feed(tracker(line), steps + GONE)) == 1 and feed(tracker(line, hidden=[pillar]), steps + GONE) == []


def test_whether_a_way_meets_a_place():
    place = parse_zones([{"name": "P", "polygon": [[0.4, 0.4], [0.6, 0.4], [0.5, 0.6]]}])[0]
    for a, b, want in (
            ((0.3, 0.45), (0.7, 0.45), True), ((0.7, 0.45), (0.3, 0.45), True), ((0.5, 0.2), (0.5, 0.9), True),
            ((0.3, 0.3), (0.7, 0.7), True), ((0.5, 0.3), (0.5, 0.45), True),  # the last ends in it
            ((0.3, 0.45), (0.4, 0.45), False), ((0.6, 0.45), (0.9, 0.45), False), ((0.3, 0.39), (0.7, 0.39), False),
            ((0.3, 0.61), (0.7, 0.61), False), ((0.4, 0.5), (0.43, 0.6), False), ((0.6, 0.5), (0.57, 0.6), False),
            ((0.4, 0.5), (0.46, 0.5), True), ((0.6, 0.5), (0.54, 0.5), True), ((0.2, 0.5), (0.5, 0.1), False),
            ((0.5, 0.9), (0.8, 0.5), False), ((0.1, 0.4), (0.3, 0.4), False), ((0.7, 0.4), (0.9, 0.4), False),
            ((0.5, 0.7), (0.5, 0.9), False), ((0.5, 0.1), (0.5, 0.3), False)):
        assert rule._touches(a, b, place) is want, (a, b)


def test_which_line_is_at_a_hidden_place():
    def at(line, place):
        tr = tracker(line, hidden=[place])
        return tr.lines.touches_hidden()
    line = Line("Gate", (0.7, 0.6), (0.3, 0.5))
    for place, want in ((rect("P", 0.0, 0.29, 0, 1), False), (rect("P", 0.0, 0.31, 0, 1), True),
                        (rect("P", 0.71, 1, 0, 1), False), (rect("P", 0.69, 1, 0, 1), True),
                        (rect("P", 0, 1, 0, 0.49), False), (rect("P", 0, 1, 0, 0.51), True),
                        (rect("P", 0, 1, 0.9, 1), True)):
        assert at(line, place) is want and at(Line("Gate", line.end, line.start), place) is want
    assert tracker(line).lines.touches_hidden() is False
    tr = tracker(line)
    tr.lines.hidden = None
    assert tr.lines.touches_hidden() is False


def test_where_the_feet_may_be():
    b = (0.4, 0.3, 0.6, 0.7)  # 0.4 high: its feet may be from 0.62 down to the end, and as wide as it is
    for place, want in ((rect("P", 0, 1, 0.0, 0.615), False), (rect("P", 0, 1, 0.0, 0.625), True),
                        (rect("P", 0, 1, 0.98, 1.0), True), (rect("P", 0.0, 0.395, 0, 1), False),
                        (rect("P", 0.0, 0.405, 0, 1), True), (rect("P", 0.605, 1, 0, 1), False),
                        (rect("P", 0.595, 1, 0, 1), True)):
        assert rule.maybe_in([place], b) is want
    assert rule.maybe_in([], b) is False


def test_people_of_a_protected_zone_are_never_counted_at_the_line_beside_it():
    cases = _script()
    for place, (polygon, _, at) in cases.PLACES.items():
        private = parse_zones([{"name": "Private", "polygon": polygon}])
        for wrong in cases.WRONG:
            for n in range(6):
                pictures = cases.people_inside(random.Random(n), place, wrong, 0.05)
                assert cases.count(pictures, at(0.05), private, guess=False)[1].total() == 0, (place, wrong, n)
    # and that is the rule, and not the scenes
    kept, rule.maybe_in = rule.maybe_in, lambda zones, b: False
    try:
        polygon, _, at = cases.PLACES["below"]
        private = parse_zones([{"name": "Private", "polygon": polygon}])
        assert sum(cases.count(cases.people_inside(random.Random(n), "below", "head only, 10-20%", 0.05), at(0.05),
                               private, guess=False)[1].total() for n in range(20))
    finally:
        rule.maybe_in = kept


def _script():
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location("line_cases", SCRIPTS / "line_cases.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["line_cases"] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(SCRIPTS))


def test_the_made_up_cases_go_on_as_they_were_measured():
    cases = _script()
    least = {"towards_4s": 95, "two_side_by_side": 95, "sideways_5s": 95, "sideways_2.5s": 90, "car_2.6s": 90,
             "turns_back_on_the_line": 95, "goes_over_and_back": 95, "legs_hidden_for_3s_before_the_line": 95,
             "appears_beyond_with_hidden_legs": 95, "round_the_end": 95, "legs_go_and_come_back_in_1s": 95,
             "comes_nearer_4s_not_seen_for_1s": 95, "goes_away_4s_not_seen_for_1s": 95, "stands_on_it_10_minutes": 100}
    for name, percent in least.items():
        n = 1 if "10_minutes" in name else 20
        got = [cases.run(name, k, 8, "easy") for k in range(n)]
        assert 100 * sum(right for right, _ in got) / n >= percent, name
        assert not any(false for _, false in got), name


# -- lines from a file -------------------------------------------------------------------------------------------------
def test_what_a_line_is():
    good = {"name": "Gate", "points": [[0.1, 0.5], [0.15, 0.5]]}
    assert parse_lines([good]) == [Line("Gate", (0.1, 0.5), (0.15, 0.5))] and parse_lines([]) == []
    names = [{**good, "name": n} for n in ("A", "B", "C", "D", "E")]
    assert len(parse_lines(names[:4])) == 4
    for bad in (None, {}, "x", names, [good, good], [{"name": "Gate"}], [{**good, "more": 1}], ["x"],
                *([{**good, "points": p}] for p in (
                    None, [[0.1, 0.5]], [[0.1, 0.5], [0.149, 0.5]], [[0.1, 0.5], [1.1, 0.5]], [[0, 0], [1, 1], [1, 0]],
                    [[0.1, 0.5], [0.3]], [[0.1, True], [0.3, 0.5]], [[0.1, "x"], [0.3, 0.5]], [[0, 0], [0, math.nan]],
                    [5, 6])),
                *([{**good, "name": n}] for n in ("", "1x", "a" * 65, "x/y", 5, None, "aa:bb:cc:dd:ee:ff"))):
        with pytest.raises(ValueError, match="lines: 0-4"):
            parse_lines(bad)
