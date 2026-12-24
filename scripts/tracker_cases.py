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
        return list(out.items())


@dataclass
class Thing:
    """Somebody or something. `path(t)` is the bottom centre of the box, or None while it is not to be seen."""
    path: Callable[[float], tuple[float, float] | None]
    size: tuple[float, float] = (0.1, 0.4)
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


@dataclass
class Result:
    exact: int = 0
    clean: int = 0  # each was counted by one track of its own: not right by two errors that cancel out
    missed: int = 0
    double: int = 0
    mixed: int = 0  # reported tracks that hold at least 3 sightings each of two different people
    wrong_way: int = 0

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
            w, h = thing.size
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


def run(tracker: Callable[..., Tracker], name: str, seed: int, fps: float, level: str) -> Result:
    r = random.Random(crc32(f"{name}/{seed}/{fps}/{level}".encode()))
    scene = CASES[name](r)
    tr = tracker(parse_zones([{"name": n, "polygon": [[a, 0], [b, 0], [b, 1], [a, 1]]} for n, a, b in scene.zones]))
    holds: dict[str, Counter] = {}
    moves = []
    t = 0.0
    for t, seen in frames(scene, r, fps, level):
        now = T0 + timedelta(seconds=scene.clock(t))
        moves += tr.update([Detection(thing.kind, box, 0.9) for thing, box in seen], now)
        who = {id(box): k for thing, box in seen for k, x in enumerate(scene.things) if x is thing}
        for track in tr.tracks:
            if id(track.box) in who:
                holds.setdefault(track.track_id, Counter())[who[id(track.box)]] += 1
    moves += tr.update([], T0 + timedelta(seconds=scene.clock(t) + 60))
    got = Counter((m.track.kind, m.zone) for m in moves if m.action == "entered")
    want = Counter((x.kind, z) for x in scene.things if x.real for z in x.want)
    left = [m for m in moves if m.action == "exited"]
    if name != "clock_back":  # an old limit, also before: an exit then can be lost, or carry a dwell below 0
        assert Counter((m.track.kind, m.zone) for m in left) == got and all(m.dwell_s >= 0 for m in left)
    out = Result(int(got == want), 0, (want - got).total(), (got - want).total())
    told = {m.track.track_id for m in moves}
    out.mixed = sum(sum(n >= 3 for n in holds[k].values()) > 1 for k in told)
    mine = Counter((holds[m.track.track_id].most_common(1)[0][0], m.zone) for m in moves if m.action == "entered")
    own = Counter((k, z) for k, x in enumerate(scene.things) if x.real for z in x.want)
    out.clean = int(mine == own and not out.mixed)
    ways = Counter(m.direction for m in left)
    out.wrong_way = (Counter(x.way for x in scene.things if x.way) - ways).total() if len(scene.zones) == 1 else 0
    return out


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
                    for k in vars(was)))


if __name__ == "__main__":
    main()
