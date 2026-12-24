"""Compare the tracker with the one before ADR-0036 on made-up tracks: who is counted once, missed, or counted twice.

    PYTHONPATH=packages/event-schema:packages/plugin-sdk:adapters/vision python scripts/tracker_cases.py
    ... --runs 100 --fps 8 5 2 1 --case pass_fast hidden_2s     # some cases (default: all)

Every path, size, shake and gap here is invented, with fixed random seeds: the same call prints the same table. It
says which rule is better in these cases, and nothing about how well a real camera counts.
"""
from __future__ import annotations

import argparse
import math
import random
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zlib import crc32

from signalweave_adapter_vision.detector import Detection
from signalweave_adapter_vision.tracker import Tracker, iou
from signalweave_adapter_vision.zones import parse_zones

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)
FRAME = [("frame", 0.0, 1.0)]
HALVES = [("left", 0.0, 0.5), ("right", 0.5, 1.0)]  # they touch
LEVELS = {"easy": (0.02, 0.05), "hard": (0.05, 0.15)}  # shake as a share of the box, share of sightings missing


class Before(Tracker):
    """The pairing before ADR-0036: overlap with the last box only."""

    def _pairs(self, detections, now):
        found = sorted(((iou(t.box, d.box), i, j) for i, t in enumerate(self.tracks)
                        for j, d in enumerate(detections) if t.kind == d.kind), reverse=True)
        out: dict[int, int] = {}
        for score, i, j in found:
            if score >= self.min_iou and i not in out and j not in out.values():
                out[i] = j
        return [(i, j, False) for i, j in out.items()]


@dataclass
class Thing:
    """Somebody or something. `path(t)` is the bottom centre of the box, or None while it is not to be seen."""
    path: Callable[[float], tuple[float, float] | None]
    size: tuple[float, float] | Callable[[float], tuple[float, float]] = (0.1, 0.4)  # or by time
    kind: str = "person"
    want: tuple[str, ...] = ("frame",)  # the zones it should be reported to enter, once each
    way: str | None = None  # the direction its exit should have
    real: bool = True  # False: a false detection


@dataclass
class Scene:
    things: list[Thing]  # who stands in front comes first
    seconds: float
    zones: list = field(default_factory=lambda: FRAME)
    burst: float = 0.0  # share of the time in which the detector finds nothing at all, in bursts of about 0.7 s
    jump: float = 0.0  # share of the boxes that are drawn far off
    clock: Callable[[float], float] = lambda t: t


def line(x0, x1, start, end, y=0.9, y1=None):
    """Goes evenly from x0 to x1 between two times, and is only there then."""
    def at(t):
        if not start <= t <= end:
            return None
        k = (t - start) / (end - start)
        return x0 + (x1 - x0) * k, y + ((y if y1 is None else y1) - y) * k
    return at


def hidden(path, *gaps):
    return lambda t: None if any(a <= t < b for a, b in gaps) else path(t)


def points(*stops, y=0.9):
    """Through (time, x) places in turn, evenly between them."""
    def at(t):
        for (t0, a), (t1, b) in zip(stops, stops[1:], strict=False):
            if t0 <= t <= t1:
                return a + (b - a) * (t - t0) / (t1 - t0), y
        return None
    return at


def across(seconds, start=0.0, back=False, y=0.9):
    return line(1.05, -0.05, start, start + seconds, y) if back else line(-0.05, 1.05, start, start + seconds, y)


CASES: dict[str, Callable[[random.Random], Scene]] = {}


def case(fn):
    CASES[fn.__name__] = fn
    return fn


CAR = {"size": (0.3, 0.25), "kind": "vehicle"}


@case
def walk_slow(r):
    s = r.uniform(4.5, 5.5)
    return Scene([Thing(across(s), way="right")], s)


@case
def walk_fast(r):
    s = r.uniform(2.3, 2.8)
    return Scene([Thing(across(s), way="right")], s)


@case
def walk_towards(r):
    return Scene([Thing(line(0.4, 0.5, 0, 4, 0.5, 0.95), way="down")], 4)


@case
def car(r):
    s = r.uniform(2.6, 3.2)
    return Scene([Thing(line(-0.1, 1.1, 0, s), way="right", **CAR)], s)


@case
def stand(r):
    return Scene([Thing(lambda t: (0.4 + 0.01 * math.sin(t), 0.9), way="stationary")], 40)


@case
def pass_slow(r):
    s, late = r.uniform(4.5, 5.5), r.uniform(0, 1)
    return Scene([Thing(across(s), way="right"), Thing(across(s, late, True), way="left")], s + 1)


@case
def pass_fast(r):
    s, late = r.uniform(2.6, 3.2), r.uniform(0, 0.6)
    return Scene([Thing(across(s), way="right"), Thing(across(s, late, True), way="left")], s + 1)


@case
def pass_at_other_heights(r):
    s, late = r.uniform(3, 5), r.uniform(0, 1)
    return Scene([Thing(across(s), way="right"), Thing(across(s, late, True, 0.75), way="left")], s + 1)


@case
def side_by_side(r):
    s = r.uniform(3, 5)
    return Scene([Thing(across(s), way="right"), Thing(across(s, 0.05, y=0.8), way="right")], s + 0.1)


@case
def behind_close(r):
    s = r.uniform(3, 5)
    return Scene([Thing(across(s), way="right"), Thing(across(s, 0.13 * s), way="right")], s * 1.13)


@case
def behind_far(r):
    s = r.uniform(3, 5)
    return Scene([Thing(across(s), way="right"), Thing(across(s, 0.3 * s), way="right")], s * 1.3)


@case
def one_stops(r):
    s, x = r.uniform(3, 4), r.uniform(0.4, 0.6)
    t = x * s
    return Scene([Thing(across(s, 0.13 * s), way="right"),
                  Thing(points((0, 0), (t, x), (t + 6, x)), way="right")], t + 6)


@case
def turns_back(r):
    x, t = r.uniform(0.5, 0.7), r.uniform(2, 3)
    return Scene([Thing(points((0, 0), (t, x), (2 * t, 0)))], 2 * t)


@case
def both_turn_back(r):
    t = r.uniform(2, 3)
    return Scene([Thing(points((0, 0), (t, 0.46), (2 * t, 0))), Thing(points((0, 1), (t, 0.54), (2 * t, 1)))], 2 * t)


@case
def one_turns_one_goes_on(r):
    s, x = r.uniform(3, 4), r.uniform(0.4, 0.6)
    t = x * s
    return Scene([Thing(points((0, 0), (t, x), (2 * t, 0))), Thing(across(s, 0.13 * s), way="right")], 2 * t + s)


@case
def group_of_4(r):
    s = r.uniform(3.5, 5)
    return Scene([Thing(across(s, 0.15 * s * i, y=0.9 - 0.05 * (i % 2)), way="right") for i in range(4)], s * 1.5)


@case
def row_of_cars(r):
    s = r.uniform(3, 4)
    gap = 0.34 * s
    return Scene([Thing(line(-0.1, 1.1, i * gap, s + i * gap), way="right", **CAR) for i in range(3)], s + 2.1 * gap)


@case
def car_overtakes(r):
    s = r.uniform(5, 6)
    return Scene([Thing(line(-0.1, 1.1, 0.3 * s, 0.9 * s), way="right", **CAR),
                  Thing(line(-0.1, 1.1, 0, s, 0.8), way="right", **CAR)], s)


@case
def crowd(r):
    things = []
    for i in range(6):
        s, y = r.uniform(3.5, 7), r.uniform(0.7, 0.95)
        things.append(Thing(across(s, r.uniform(0, 4), i % 2 == 1, y), way="left" if i % 2 else "right"))
    return Scene(sorted(things, key=lambda x: -max(p[1] for k in range(30) if (p := x.path(k / 2)))), 11)


def _hidden(seconds):
    def make(r):
        s, at = r.uniform(8, 10), r.uniform(2.2, 2.6)
        return Scene([Thing(hidden(across(s), (at, at + seconds)), way="right")], s)
    make.__name__ = f"hidden_{seconds:g}s"
    return case(make)


for _s in (1, 1.5, 2, 3, 5):
    _hidden(_s)


@case
def hidden_fast_1s(r):
    s, at = r.uniform(4, 5), r.uniform(1.5, 2)
    return Scene([Thing(hidden(across(s), (at, at + 1)), way="right")], s)


@case
def hidden_and_stops(r):
    x, t = r.uniform(0.4, 0.6), r.uniform(2, 3)  # stops behind something, and is seen there again
    return Scene([Thing(hidden(points((0, 0), (t, x), (t + 6, x)), (t - 0.2, t + 2)), way="right")], t + 6)


@case
def walks_on_and_waits(r):
    x, t, more = r.uniform(0.4, 0.6), r.uniform(2, 3), 0.4  # out of sight, 0.4 s further on, then stands; seen again
    speed = x / t
    back = t + r.uniform(1.4, 2.9)
    y = x + more * speed
    path = points((0, 0), (t, x), (t + more, y), (back + 5, y))
    return Scene([Thing(hidden(path, (t, back)), way="right")], back + 5)


@case
def waits_and_walks_on(r):
    x, t, more = r.uniform(0.3, 0.5), r.uniform(2, 3), 0.4  # the same, but goes on 0.5 s after being seen again
    speed = x / t
    back = t + r.uniform(1.4, 2.9)
    y = x + more * speed
    end = back + 0.5 + (1 - y) / speed
    return Scene([Thing(hidden(points((0, 0), (t, x), (t + more, y), (back + 0.5, y), (end, 1)), (t, back)),
                        way="right")], end)


def _door(name, wait):
    """One goes in at a door at the side of the picture; `wait` seconds later another comes out and walks back."""
    def make(r):
        v, w = r.uniform(0.15, 0.35), r.uniform(0.16, 0.24)
        x = r.uniform(0.6, 0.8)
        t, out = x / v, x / v + wait
        return Scene([Thing(points((0, 0), (t, x)), (w, 0.5), way="right"),
                      Thing(points((out, x), (out + x / v, 0)), (w, 0.5), way="left")], out + x / v)
    make.__name__ = name
    return case(make)


for _w in (1, 2.5, 4):
    _door(f"door_{_w:g}s", _w)


@case
def bursts(r):
    s = r.uniform(4, 6)
    return Scene([Thing(across(s), way="right")], s, burst=0.3)


@case
def bursts_pass(r):
    s = r.uniform(4, 6)
    return Scene([Thing(across(s), way="right"), Thing(across(s, 0.4, True), way="left")], s + 0.5, burst=0.3)


@case
def jumping_boxes(r):
    s = r.uniform(4, 6)
    return Scene([Thing(across(s), way="right")], s, jump=0.1)


@case
def jumping_pair(r):
    s = r.uniform(4, 6)
    return Scene([Thing(across(s), way="right"), Thing(across(s, 0.2 * s), way="right")], s * 1.2, jump=0.1)


@case
def person_before_parked_car(r):
    s = r.uniform(3, 5)
    return Scene([Thing(across(s, 4), way="right"), Thing(lambda t: (0.5, 0.85), way="stationary", **CAR)], 12)


@case
def car_before_parked_car(r):
    s = r.uniform(3, 4)
    return Scene([Thing(line(-0.1, 1.1, 4, 4 + s, 0.95), way="right", **CAR),
                  Thing(lambda t: (0.5, 0.85), way="stationary", **CAR)], 12)


def _follows(name, wait, ahead, speed=0.2):
    """One walks out of sight at a door; `wait` seconds later another comes out `ahead` of there, and walks back."""
    def make(r):
        t, w = 0.55 / speed, r.uniform(*wait)
        x = 0.55 + ahead
        return Scene([Thing(points((0, 0), (t, 0.55)), way="right"),
                      Thing(points((t + w, x), (t + w + x / speed, 0)), way="left")], t + w + x / speed)
    make.__name__ = name
    return case(make)


_follows("other_at_the_same_place", (0.3, 4), 0.0)
_follows("other_just_ahead", (0.3, 4), 0.15)
_follows("other_just_ahead_soon", (0.2, 1.2), 0.15)
_follows("other_further_ahead_fast", (0.3, 4), 0.3, 0.35)


@case
def false_box_ahead(r):
    s = r.uniform(4, 6)
    a, x = r.uniform(1, 2), r.uniform(0.08, 0.2)
    walker = across(s)
    return Scene([Thing(walker, way="right"),
                  Thing(lambda t: (walker(t)[0] + x, 0.9) if a <= t < a + 0.6 else None, real=False)], s)


@case
def false_box_flickers(r):
    s = r.uniform(4, 6)
    x = r.uniform(0.4, 0.7)  # a thing beside the path that is taken for a person now and then
    return Scene([Thing(across(s), way="right"),
                  Thing(lambda t: (x, 0.88) if int(t * 7.3 + x * 50) % 6 == 0 else None, real=False)], s)


@case
def zones_that_touch(r):
    s = r.uniform(5, 7)
    return Scene([Thing(across(s), way="right", want=("left", "right"))], s, HALVES)


@case
def zones_that_touch_pass(r):
    s = r.uniform(5, 7)
    return Scene([Thing(across(s), want=("left", "right")), Thing(across(s, 0.3, True), want=("left", "right"))],
                 s + 0.3, HALVES)


@case
def stand_where_zones_touch(r):
    return Scene([Thing(lambda t: (0.48, 0.9), want=("left",))], 30, HALVES)


@case
def clock_back(r):
    s, at, by = r.uniform(5, 6), r.uniform(2.5, 3.5), r.uniform(0.2, 30)
    return Scene([Thing(across(s), way="right")], s, clock=lambda t: t if t < at else t - by)


@case
def clock_ahead(r):
    s, at, by = r.uniform(5, 6), r.uniform(2.5, 3.5), r.uniform(0.2, 4)
    return Scene([Thing(across(s), way="right")], s, clock=lambda t: t if t < at else t + by)


# Written after the rules, to see whether they hold elsewhere. Two limits (BRISK, and what is now PROOF) were then
# changed because of `held_door_at_the_back`; the `new_` cases below came after that, and nothing was changed for them.
TUNED = list(CASES)


@case
def held_door_any_gap(r):
    v, u, w = r.uniform(0.12, 0.4), r.uniform(0.12, 0.4), r.uniform(0.08, 0.2)
    x, wait, size = r.uniform(0.4, 0.9), r.uniform(0.8, 4.8), (w, r.uniform(2, 4) * w)
    out = x / v + wait
    return Scene([Thing(points((0, 0), (x / v, x)), size, way="right"),
                  Thing(points((out, x), (out + x / u, 0)), size, way="left")], out + x / u)


@case
def held_door_same_way(r):
    v, wait = r.uniform(0.15, 0.3), r.uniform(0.8, 4.8)  # in at a door, and another goes on from there the same way
    x = r.uniform(0.4, 0.5)
    out = x / v + wait
    return Scene([Thing(points((0, 0), (x / v, x)), way="right"),
                  Thing(points((out, x), (out + (1 - x) / v, 1)), way="right")], out + (1 - x) / v)


@case
def held_door_at_the_back(r):
    s, wait, x = r.uniform(2.2, 4), r.uniform(0.8, 4.8), r.uniform(0.3, 0.7)  # away from the camera and towards it
    out = s + wait
    return Scene([Thing(line(x, x, 0, s, 0.95, 0.5), way="up"), Thing(line(x, x, out, out + s, 0.5, 0.95), way="down")],
                 out + s)


@case
def held_two_in_one_out(r):
    v, gap, wait = r.uniform(0.15, 0.3), r.uniform(1.5, 2.5), r.uniform(1, 3)
    t = 0.6 / v
    out = t + gap + wait
    return Scene([Thing(points((0, 0), (t, 0.6)), way="right"), Thing(points((gap, 0), (gap + t, 0.6)), way="right"),
                  Thing(points((out, 0.6), (out + t, 0)), way="left")], out + t)


@case
def held_two_behind_a_pillar(r):
    s, x = r.uniform(4, 7), r.uniform(0.4, 0.6)
    late, half = r.uniform(0, 1.5), r.uniform(0.03, 0.12)

    def pillar(path):
        return lambda t: p if (p := path(t)) and abs(p[0] - x) > half else None
    return Scene([Thing(pillar(across(s)), way="right"), Thing(pillar(across(s, late, True)), way="left")], s + late)


@case
def held_small_and_far(r):
    s = r.uniform(5, 9)
    return Scene([Thing(across(s, i * r.uniform(1, 2), i == 1, 0.5 + 0.02 * i), (0.04, 0.14),
                        way="left" if i == 1 else "right") for i in range(3)], s + 4)


@case
def held_to_and_fro(r):
    p, a = r.uniform(2, 5), r.uniform(0.05, 0.25)
    return Scene([Thing(lambda t: (0.5 + a * math.sin(2 * math.pi * t / p), 0.9))], 20, burst=0.2)


@case
def held_dog_and_owner(r):
    s = r.uniform(4, 6)
    x = r.uniform(0.08, 0.14)
    return Scene([Thing(lambda t: (t / s + x + 0.05 * math.sin(4 * t), 0.9), (0.12, 0.12), "animal"),
                  Thing(across(s), way="right")], s)


@case
def held_car_stops_behind_a_van(r):
    t, x, wait = r.uniform(1.8, 2.5), r.uniform(0.45, 0.6), r.uniform(0.8, 4)
    return Scene([Thing(hidden(points((0, -0.1), (t, x), (t + 10, x)), (t, t + wait)), way="right", **CAR)], t + 10)


@case
def held_group_splits(r):
    s, x = r.uniform(4, 6), r.uniform(0.4, 0.6)
    t = x * s
    return Scene([Thing(points((0, 0), (t, x), (2 * t, 0), y=0.95)), Thing(across(s, 0.4, y=0.85), way="right"),
                  Thing(points((0.9, 0), (t + 0.9, x - 0.05), (t + 5, x - 0.05), y=0.75), way="right")], 2 * t + 5)


HELD = [n for n in CASES if n not in TUNED]


@case
def new_busy_door(r):
    """A minute at one door: people go in and come out, about 15 a minute, from both sides and from the front."""
    things, t = [], 0.0
    x, y = r.uniform(0.4, 0.6), r.uniform(0.55, 0.7)
    while (t := t + max(0.8, r.expovariate(0.25))) < 60:
        s, (x0, y0) = r.uniform(2.5, 5), r.choice(((0.0, y + 0.1), (1.0, y + 0.1), (x + 0.1, 0.98)))
        inside = r.random() < 0.5
        path = line(x0, x, t, t + s, y0, y) if inside else line(x, x0, t, t + s, y, y0)
        things.append(Thing(path, (0.09, 0.35)))
    return Scene(things, 66)


@case
def new_walks_waits_returns(r):
    s, x, wait = r.uniform(2, 4), r.uniform(0.4, 0.8), r.uniform(0.5, 5)
    path = points((0, 0), (s, x), (s + wait, x), (2 * s + wait, 0))
    return Scene([Thing(path)], 2 * s + wait, burst=0.15)


@case
def new_slanting_door(r):
    s, u, wait = r.uniform(2.2, 4), r.uniform(2.2, 4), r.uniform(0.8, 4.8)
    out = s + wait
    return Scene([Thing(line(0.05, 0.6, 0, s, 0.95, 0.6)), Thing(line(0.6, 0.95, out, out + u, 0.6, 0.95))], out + u)


@case
def new_child_and_adult(r):
    s, late = r.uniform(3.5, 6), r.uniform(0.2, 0.8)
    return Scene([Thing(across(s, late), (0.07, 0.2), way="right"), Thing(across(s), way="right")], s + late)


NEW = [n for n in CASES if n.startswith("new_")]


# Written after the second review. STEADY_S was chosen with the first one of these.
@case
def sways_before_a_bad_detector(r):
    far, each = r.uniform(0.01, 0.04), r.uniform(2, 5)
    return Scene([Thing(lambda t: (0.5 + far * math.sin(math.tau * t / each), 0.9))], 40, burst=0.3)


@case
def stands_then_leaves_unseen(r):
    a, gap, s, way = r.uniform(4, 10), r.uniform(1, 3), r.uniform(2, 4), r.choice((-1, 1))
    go = a + gap - 0.3
    return Scene([Thing(hidden(points((0, 0.5), (go, 0.5), (go + s, 0.5 + way / 2)), (a, a + gap)))], a + gap + s)


@case
def paces_before_a_good_detector(r):
    leg, near, far = r.uniform(2, 5), r.uniform(0.2, 0.4), r.uniform(0.6, 0.8)
    return Scene([Thing(points(*((leg * k, far if k % 2 else near) for k in range(37))))], 60)


def _perspective(near, far, start, end, x):
    """Somebody of 1.7 m walks straight between two distances (m) from a camera 2.5 m up that looks a little down."""
    def z(t):
        return near + (far - near) * (t - start) / (end - start)
    return Thing(lambda t: (x, 0.25 + 1.0 * 2.5 / z(t)) if start <= t <= end else None,
                 lambda t: (0.34 / z(t), 1.7 / z(t)))


@case
def door_far_away(r):
    """In at a door 8 to 14 m from the camera, and somebody else out of it towards the camera."""
    z, s, u, wait = r.uniform(8, 14), r.uniform(3, 6), r.uniform(3, 6), r.uniform(0.8, 4.5)
    out = s + wait
    return Scene([_perspective(3.5, z, 0, s, 0.5), _perspective(z, 3.5, out, out + u, 0.5)], out + u)


REVIEW = ["sways_before_a_bad_detector", "stands_then_leaves_unseen", "paces_before_a_good_detector", "door_far_away"]


# Written last, and nothing was changed because of them.
@case
def last_queue(r):
    """Three wait behind each other and move up by one place every few seconds."""
    each, place = r.uniform(4, 8), 0.13
    def path(k):
        stops = [(0, 0.8 - place * k)]
        for n in range(k + 1):
            t = each * (n + 1)
            stops += [(t, stops[-1][1]), (t + 0.7, stops[-1][1] + place)]
        return points(*stops, (stops[-1][0] + 1, 1.05))
    return Scene([Thing(path(k)) for k in range(3)], each * 3 + 3, burst=0.1)


@case
def last_waits_while_others_pass(r):
    far, each = r.uniform(0.01, 0.03), r.uniform(2, 5)
    things = [Thing(lambda t: (0.5 + far * math.sin(math.tau * t / each), 0.95), (0.11, 0.42))]
    things += [Thing(across(r.uniform(3, 6), 3 + 7 * k + r.uniform(0, 3), r.random() < 0.5, 0.85)) for k in range(4)]
    return Scene(things, 38)


@case
def last_looks_in_and_leaves(r):
    """Goes to a door, is gone for 1 to 4 s, and comes out again the same way: one person, two visits at most."""
    s, x, wait, u = r.uniform(2.5, 4), r.uniform(0.4, 0.7), r.uniform(1, 4), r.uniform(2.5, 4)
    path = points((0, 0), (s, x), (s + wait, x), (s + wait + u, 0))
    return Scene([Thing(hidden(path, (s, s + wait)))], s + wait + u)


@case
def last_two_cars_and_a_walker(r):
    a, b, s = r.uniform(3, 5), r.uniform(1, 3), r.uniform(4, 6)
    return Scene([Thing(across(s, y=0.95), way="right"), Thing(line(1.15, -0.15, 0, a, 0.8), way="left", **CAR),
                  Thing(line(1.15, -0.15, b, b + a, 0.8), way="left", **CAR)], max(s, a + b))


LAST = [n for n in CASES if n.startswith("last_")]


def _site(a_minute):
    """A minute at a site: people come at random, both ways, at different speeds and depths; one in seven stops."""
    def make(r):
        things, t = [], 0.0
        while (t := t + r.expovariate(a_minute / 60)) < 60:
            s, y, back = r.uniform(2.5, 8), r.uniform(0.65, 0.98), r.random() < 0.5
            path = across(s, t, back, y)
            if r.random() < 1 / 7:
                x, stay = r.uniform(0.3, 0.7), r.uniform(1, 6)
                k = s * x
                ends = ((t, 1), (t + k, 1 - x), (t + k + stay, 1 - x), (t + s + stay, 0)) if back else (
                    (t, 0), (t + k, x), (t + k + stay, x), (t + s + stay, 1))
                path = points(*ends, y=y)
            things.append(Thing(path, (0.1 * y, 0.4 * y), way="left" if back else "right"))
        return Scene(sorted(things, key=lambda x: -max(p[1] for k in range(160) if (p := x.path(k / 2)))), 75)
    make.__name__ = f"site_{a_minute}_a_minute"
    return case(make)


SITES = [_site(n).__name__ for n in (4, 12, 30)]


@dataclass
class Result:
    exact: int = 0
    clean: int = 0  # each was counted by one track of its own: not right by two errors that cancel out
    missed: int = 0
    double: int = 0
    mixed: int = 0  # reported tracks that hold at least 3 sightings each of two different people
    wrong_way: int = 0
    people: int = 0

    def add(self, other: Result) -> None:
        for k in vars(self):
            setattr(self, k, getattr(self, k) + getattr(other, k))


def frames(scene: Scene, r: random.Random, fps: float, level: str):
    """(time, [(thing, box)]) for each picture. A box ends at the edge of the picture. Who is covered by 60% or more
    is not found."""
    shake, gone = LEVELS[level]
    t, quiet, out = r.uniform(0, 1 / fps), 0.0, []
    while t <= scene.seconds:
        if scene.burst and r.random() < scene.burst / 0.7 / fps:
            quiet = t + r.uniform(0.4, 1.0)
        seen: list[tuple[Thing, tuple]] = []
        for thing in scene.things:
            place = thing.path(t)
            w, h = thing.size(t) if callable(thing.size) else thing.size
            miss, jumps = r.random() < gone, r.random() < scene.jump
            e = [r.gauss(0, shake) for _ in range(4)]
            off = r.choice((-1, 1)) * r.uniform(0.4, 0.9) * w if jumps else 0.0
            if place is None:
                continue
            x, y = place
            box = (max(0.0, x - w / 2 + e[0] * w + off), max(0.0, y - h + e[1] * h),
                   min(1.0, x + w / 2 + e[2] * w + off), min(1.0, y + e[3] * h))
            if box[2] - box[0] < 0.3 * w or any(_covered(box, b) >= 0.6 for _, b in seen):
                continue
            if not miss and t >= quiet:
                seen.append((thing, box))
        out.append((t, seen))
        t += r.uniform(0.9, 1.1) / fps
    return out


def _covered(box, by) -> float:
    w, h = min(box[2], by[2]) - max(box[0], by[0]), min(box[3], by[3]) - max(box[1], by[1])
    return max(0.0, w) * max(0.0, h) / ((box[2] - box[0]) * (box[3] - box[1]))


def _guesses(tr: Tracker) -> list[tuple]:
    """(track that is perhaps an older one, that older one, its sightings)."""
    found = []
    for t in tr.tracks:
        if old := getattr(t, "after", None):
            found += [(x, old, old.hits) for x in (t, getattr(t, "stayed", None)) if x]
    return found


def _join(holds: dict[str, Counter], guesses: list[tuple], tr: Tracker) -> None:
    """What was taken for an older track is gone, and that one, which got no box meanwhile, holds its sightings."""
    for t, old, hits in guesses:
        if old.hits > hits and not any(t is x for x in tr.tracks):
            holds.setdefault(old.track_id, Counter()).update(holds.pop(t.track_id, Counter()))


def run(tracker: Callable[..., Tracker], name: str, seed: int, fps: float, level: str) -> Result:
    fps = float(fps)  # the seed is made of it, and 8 and 8.0 must give the same
    r = random.Random(crc32(f"{name}/{seed}/{fps}/{level}".encode()))
    scene = CASES[name](r)
    tr = tracker(parse_zones([{"name": n, "polygon": [[a, 0], [b, 0], [b, 1], [a, 1]]} for n, a, b in scene.zones]))
    holds: dict[str, Counter] = {}
    moves = []
    t = 0.0
    for t, seen in frames(scene, r, fps, level):
        now = T0 + timedelta(seconds=scene.clock(t))
        guesses = _guesses(tr)
        moves += tr.update([Detection(thing.kind, box, 0.9) for thing, box in seen], now)
        _join(holds, guesses, tr)
        who = {id(box): k for thing, box in seen for k, x in enumerate(scene.things) if x is thing}
        for track in tr.tracks:
            if id(track.box) in who:
                holds.setdefault(track.track_id, Counter())[who[id(track.box)]] += 1
    guesses = _guesses(tr)
    moves += tr.update([], T0 + timedelta(seconds=scene.clock(t) + 60))
    _join(holds, guesses, tr)
    got = Counter((m.track.kind, m.zone) for m in moves if m.action == "entered")
    want = Counter((x.kind, z) for x in scene.things if x.real for z in x.want)
    left = [m for m in moves if m.action == "exited"]
    if name != "clock_back":  # an old limit, also before: an exit then can be lost, or carry a dwell below 0
        assert Counter((m.track.kind, m.zone) for m in left) == got and all(m.dwell_s >= 0 for m in left)
    out = Result(int(got == want), 0, (want - got).total(), (got - want).total(), people=want.total())
    told = {m.track.track_id for m in moves}
    out.mixed = sum(sum(n >= 3 for n in holds[k].values()) > 1 for k in told)
    mine = Counter((holds[m.track.track_id].most_common(1)[0][0], m.zone) for m in moves if m.action == "entered")
    own = Counter((k, z) for k, x in enumerate(scene.things) if x.real for z in x.want)
    whose = Counter(holds[k].most_common(1)[0][0] for k in told)
    out.clean = int(mine == own and not out.mixed and max(whose.values(), default=0) <= 1)
    ways = Counter(m.direction for m in left)
    out.wrong_way = (Counter(x.way for x in scene.things if x.way) - ways).total() if len(scene.zones) == 1 else 0
    return out


COLUMNS = ("exact", "clean", "missed", "double", "mixed", "wrong_way")


def total(tracker, name: str, runs: int, fps: float, level: str) -> Result:
    out = Result()
    for seed in range(runs):
        out.add(run(tracker, name, seed, fps, level))
    return out


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--runs", type=int, default=100)
    p.add_argument("--fps", type=float, nargs="+", default=[8, 5, 2, 1])
    p.add_argument("--level", nargs="+", choices=list(LEVELS), default=list(LEVELS))
    p.add_argument("--case", nargs="+", choices=list(CASES), default=list(CASES), metavar="CASE")
    a = p.parse_args(argv)
    print("Made-up tracks, before / now. Per 100 runs: right = every count right;\n"
          "clean = and each by one track of its own; missed and double = entries too few and too many;\n"
          "mixed = tracks that hold two people.")
    for fps in a.fps:
        for level in a.level:
            print(f"\n{fps:g} pictures a second, {level}, {a.runs} runs a case\n{'case':28}"
                  f"{'right':>11}{'clean':>11}{'missed':>11}{'double':>11}{'mixed':>11}{'wrong way':>11}")
            for name in a.case:
                was, now = (total(x, name, a.runs, fps, level) for x in (Before, Tracker))
                print(f"{name:28}" + "".join(
                    f"{100 * getattr(was, k) / a.runs:>5.0f} /{100 * getattr(now, k) / a.runs:>4.0f}"
                    for k in COLUMNS))
                if name in SITES and was.people:
                    print(f"{'  counted per 100 people':28}" + " / ".join(
                        f"{100 * (x.people - x.missed + x.double) / x.people:.0f}" for x in (was, now)))


if __name__ == "__main__":
    main()
