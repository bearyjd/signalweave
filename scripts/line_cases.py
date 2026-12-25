"""How often the rule of ADR-0038 counts right at a line, on made-up tracks through the real tracker.

    PYTHONPATH=packages/event-schema:packages/plugin-sdk:adapters/vision:scripts python scripts/line_cases.py
    ... --runs 100 --fps 8 5 2 --case sideways_5s goes_over_and_back      # some cases (default: all)
    ... --hidden --runs 400                                              # people beside a protected zone

Every path, size, shake and gap here is invented, with fixed random seeds: the same call prints the same table. It says
in which of these cases the rule holds, and nothing about how well a real camera counts.
"""
from __future__ import annotations

import argparse
import math
import random
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from zlib import crc32

from signalweave_adapter_vision import lines
from signalweave_adapter_vision.detector import Detection
from signalweave_adapter_vision.lines import parse_lines
from signalweave_adapter_vision.tracker import Tracker
from signalweave_adapter_vision.zones import Zone, parse_zones
from tracker_cases import CAR, T0, Scene, Thing, across, frames, hidden, line, points

LEVEL = [[0.1, 0.7], [0.9, 0.7]]  # in: towards the camera
UPRIGHT = [[0.5, 0.1], [0.5, 1.0]]  # in: to the left
FRAME = {"name": "frame", "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]]}


@dataclass
class Case:
    scene: Scene
    at: list
    want: dict[str, int]  # "person in": how many


CASES: dict[str, Callable[[random.Random], Case]] = {}


def case(fn):
    CASES[fn.__name__] = fn
    return fn


def _towards(start, seconds, x=0.5):
    return line(x, x, start, start + seconds, 0.5, 0.95)


def _away(start, seconds, x=0.5):
    return line(x, x, start, start + seconds, 0.95, 0.5)


@case
def towards_4s(r):
    return Case(Scene([Thing(_towards(0, 4))], 4), LEVEL, {"person in": 1})


@case
def two_towards_and_away(r):
    return Case(Scene([Thing(_towards(0, 4, 0.4)), Thing(_away(r.uniform(0, 1), 4, 0.6))], 5), LEVEL,
                {"person in": 1, "person out": 1})


@case
def two_side_by_side(r):
    return Case(Scene([Thing(_towards(0, 4, 0.42)), Thing(_towards(0.1, 4, 0.58))], 4.1), LEVEL, {"person in": 2})


def _sideways(name, seconds, size=None):
    def make(r):
        thing = Thing(line(-0.1, 1.1, 0, seconds), **CAR) if size else Thing(across(seconds))
        return Case(Scene([thing], seconds), UPRIGHT, {f"{thing.kind} out": 1})
    make.__name__ = name
    return case(make)


_sideways("sideways_5s", 5)
_sideways("sideways_2.5s", 2.5)


@case
def two_sideways_opposite_5s(r):
    return Case(Scene([Thing(across(5)), Thing(across(5, r.uniform(0, 1), True))], 6), UPRIGHT,
                {"person out": 1, "person in": 1})


for _s in (2.6, 2.2, 1.6):
    _sideways(f"car_{_s}s", _s, CAR)


@case
def turns_back_on_the_line(r):
    return Case(Scene([Thing(points((0, 0), (2.5, 0.5), (5, 0)))], 5), UPRIGHT, {})


@case
def turns_back_a_step_beyond(r):
    return Case(Scene([Thing(points((0, 0), (2.5, 0.53), (5, 0)))], 5), UPRIGHT, {})


@case
def two_meet_and_turn_back(r):
    return Case(Scene([Thing(points((0, 0), (2.5, 0.46), (5, 0))), Thing(points((0, 1), (2.5, 0.54), (5, 1)))], 5),
                UPRIGHT, {})


@case
def goes_over_and_back(r):
    """Over it, 3 s there, and back: both passages happened."""
    return Case(Scene([Thing(points((0, 0.1), (3, 0.7), (6, 0.7), (9, 0.1)))], 9), UPRIGHT,
                {"person out": 1, "person in": 1})


@case
def goes_a_little_over_for_1s(r):
    return Case(Scene([Thing(points((0, 0.1), (2.5, 0.6), (3.5, 0.6), (6, 0.1)))], 6), UPRIGHT, {})


@case
def stands_on_it_10_minutes(r):
    return Case(Scene([Thing(points((0, 0.1), (3, 0.5), (603, 0.5), (606, 0.1)))], 606), UPRIGHT, {})


@case
def big_box_stands_on_it_10_minutes(r):
    path = lambda t: (0.5, 0.5 + min(t, 3, 606 - t) / 3 * 0.2)  # noqa: E731
    return Case(Scene([Thing(path, (0.16, 0.42))], 606), LEVEL, {})


def _gap(seconds):
    def make(r):
        walk = line(0.5, 0.5, 0, 6 + seconds, 0.45, 0.95)  # towards the camera, and slowly: 0.05 a second
        return Case(Scene([Thing(hidden(walk, (3, 3 + seconds)))], 6 + seconds), LEVEL, {"person in": 1})
    make.__name__ = f"not_seen_for_{seconds}s_at_the_line"
    return case(make)


_gap(3)
_gap(6)


def _appears(before):
    def make(r):
        return Case(Scene([Thing(line(0.5, 0.5, 0, 3, 0.7 - before, 0.95))], 3), LEVEL, {"person in": 1})
    make.__name__ = f"seen_first_{before}_before"
    return case(make)


_appears(0.15)
_appears(0.05)


@case
def appears_beyond_with_hidden_legs(r):
    """Comes from behind a car that stands beyond the line: for half a second the box ends at the hips. Wanted: 0."""
    def size(t):
        return 0.1, 0.4 if t > 0.5 else 0.2
    walk = line(0.5, 0.5, 0, 4, 0.75, 0.95)
    return Case(Scene([Thing(lambda t: (p := walk(t)) and (p[0], p[1] - (0.2 if t <= 0.5 else 0)), size)], 4), LEVEL,
                {})


@case
def legs_hidden_for_3s_before_the_line(r):
    """Stands a little beyond the line, and a car hides the legs for 3 s. Wanted: nothing."""
    def size(t):
        return 0.1, 0.2 if 4 < t < 7 else 0.4
    return Case(Scene([Thing(lambda t: (0.5, 0.6 if 4 < t < 7 else 0.8), size)], 11), LEVEL, {})


def _legs_go(slow):
    def make(r):
        """Stands beyond the line. The legs go out of sight behind something, within so many seconds, and come back."""
        def height(t):
            return 0.4 - 0.2 * max(0.0, min(1.0, (t - 4) / slow, (9 + slow - t) / slow))
        return Case(Scene([Thing(lambda t: (0.5, 0.4 + height(t)), lambda t: (0.1, height(t)))], 14), LEVEL, {})
    make.__name__ = f"legs_go_and_come_back_in_{slow}s"
    return case(make)


for _s in (0.5, 1, 3):
    _legs_go(_s)


def _legs_go_narrower(within, shorter, narrower):
    def make(r):
        """As above, but the stride was the widest part: without the legs the box is narrower too."""
        def left(t):
            return max(0.0, min(1.0, (t - 4) / within, (9 - t) / within))
        return Case(Scene([Thing(lambda t: (0.5, 0.78 - 0.4 * shorter * left(t)), lambda t: (
            0.12 * (1 - (1 - narrower) * left(t)), 0.4 * (1 - shorter * left(t))))], 13), LEVEL, {})
    make.__name__ = f"legs_go_in_{within}s_{shorter:.0%}_shorter_width_x{narrower}".replace("%", "pc")
    return case(make)


for _s in (0.1, 1):
    for _shorter, _narrower in ((0.5, 0.8), (0.5, 0.65), (0.4, 0.8), (0.4, 0.65)):
        _legs_go_narrower(_s, _shorter, _narrower)


@case
def walks_along_behind_a_parked_car(r):
    """Beyond the line and beside it. The car hides what is below .6 of the picture where the box is behind it."""
    def left(t):
        x = 0.1 + 0.1 * t
        return max(0.0, min(0.12, x + 0.06 - 0.4, 0.65 - x + 0.06) / 0.12)
    return Case(Scene([Thing(lambda t: (0.1 + 0.1 * t, 0.78 - 0.18 * left(t)), lambda t: (
        0.12 * (1 - 0.25 * left(t)), 0.4 - 0.18 * left(t)))], 8), LEVEL, {})


def _hedge(name, seconds, left):
    def make(r):
        """Beyond the line all the time. A hedge hides up to 40% of the height, and the box is a fifth narrower."""
        return Case(Scene([Thing(lambda t: (0.5, 0.78 - 0.16 * left(t)), lambda t: (
            0.12 * (1 - 0.2 * left(t)), 0.4 * (1 - 0.4 * left(t))))], seconds), LEVEL, {})
    make.__name__ = name
    return case(make)


_hedge("goes_behind_a_hedge_and_is_lost_there", 8, lambda t: max(0.0, min(1.0, t - 4)))
_hedge("comes_out_from_behind_a_hedge", 8, lambda t: max(0.0, min(1.0, 4 - t)))


def _turns(narrower):
    def make(r):
        """Comes nearer as `comes_nearer_4s`, and turns from the side to the front on the line."""
        def size(t):
            h = 0.15 + 0.45 * t / 4
            return h / 2.2 * (1 - (1 - narrower) * max(0.0, min(1.0, (t - 1.5) / 0.5))), h
        return Case(Scene([Thing(lambda t: (0.5, 0.5 + 0.45 * t / 4), size)], 4), LEVEL, {"person in": 1})
    make.__name__ = f"comes_nearer_and_turns_width_x{narrower}"
    return case(make)


_turns(0.7)
_turns(0.6)


@case
def sits_down_a_step_beyond(r):
    """Goes away over the line, and sits down .05 beyond it."""
    down = lambda t: max(0.0, min(1.0, (t - 3) / 0.8))  # noqa: E731
    return Case(Scene([Thing(lambda t: (0.5, 0.95 - 0.3 * min(t, 3) / 3), lambda t: (0.12, 0.4 - 0.16 * down(t)))], 9),
                LEVEL, {"person out": 1})


@case
def gets_up_and_comes(r):
    """Sits .05 before the line, gets up and comes over it."""
    up = lambda t: max(0.0, min(1.0, (t - 3) / 0.8))  # noqa: E731
    walk = lambda t: (0.5, 0.65 + 0.3 * max(0.0, t - 3.8) / 3)  # noqa: E731
    return Case(Scene([Thing(walk, lambda t: (0.12, 0.24 + 0.16 * up(t)))], 6.8), LEVEL, {"person in": 1})


@case
def goes_away_and_turns_to_the_front(r):
    """Goes away over the line with the head at one height, and stands there for 20 s."""
    q = lambda t: max(0.0, 1 - t / 4)  # noqa: E731

    def size(t):
        h = 0.15 + 0.45 * q(t)
        return h / 3.1 * (1 + 0.4 * max(0.0, min(1.0, (t - 2) / 0.5))), h
    return Case(Scene([Thing(lambda t: (0.5, 0.5 + 0.45 * q(t)), size)], 24), LEVEL, {"person out": 1})


@case
def a_car_turns_on_the_line(r):
    """Seen from the side at first (2.4 times as wide as high), and from the front after the line (1.2)."""
    def size(t):
        q = max(0.0, min(1.0, (t - 1.5) / 1.5))
        return 0.36 - 0.12 * q, 0.15 + 0.05 * q
    return Case(Scene([Thing(_towards(0, 4.5), size, "vehicle")], 4.5), LEVEL, {"vehicle in": 1})


@case
def goes_away_and_comes_back(r):
    """Goes away over the line, stands there for 3 s and comes nearer again, with the head at one height."""
    q = lambda t: min(max(0.0, 1 - t / 4), 1) if t < 7 else min(1.0, (t - 7) / 4)  # noqa: E731
    size = lambda t: ((0.15 + 0.45 * q(t)) / 3, 0.15 + 0.45 * q(t))  # noqa: E731
    return Case(Scene([Thing(lambda t: (0.5, 0.5 + 0.45 * q(t)), size)], 11), LEVEL, {"person out": 1, "person in": 1})


def _nearer(gap, back=False):
    def make(r):
        """Comes nearer (or goes away) with the head at one height in the picture: the box grows from .15 to .6."""
        def q(t):
            return (4 - t if back else t) / 4
        walk = hidden(lambda t: (0.5, 0.35 + 0.15 + 0.45 * q(t)), (1.8, 1.8 + gap)) if gap else (
            lambda t: (0.5, 0.5 + 0.45 * q(t)))
        return Case(Scene([Thing(walk, lambda t: ((0.15 + 0.45 * q(t)) / 3, 0.15 + 0.45 * q(t)))], 4), LEVEL,
                    {"person out" if back else "person in": 1})
    make.__name__ = ("goes_away" if back else "comes_nearer") + "_4s" + (f"_not_seen_for_{gap}s" if gap else "")
    return case(make)


for _s in (0, 1, 2):
    _nearer(_s)
    _nearer(_s, True)


def _legs_dropped(seconds, percent, back=False):
    def make(r):
        """In single pictures the detector finds only the upper 40 to 65% of somebody who walks over the line."""
        salt = r.random()

        def whole(t):
            q = 1 - t / seconds if back else t / seconds
            return 0.5 + 0.45 * q, 0.15 + 0.45 * q

        def found(t):
            one = random.Random(f"{salt}/{t}")
            return one.uniform(0.4, 0.65) if one.random() < percent / 100 else 1.0
        return Case(Scene([Thing(lambda t: (0.5, whole(t)[0] - whole(t)[1] * (1 - found(t))),
                                 lambda t: (whole(t)[1] / 3, whole(t)[1] * found(t)))], seconds), LEVEL,
                    {"person out" if back else "person in": 1})
    make.__name__ = f"{'goes_away' if back else 'comes_nearer'}_{seconds}s_legs_dropped_in_{percent}pc"
    return case(make)


for _s, _p in ((4, 3), (4, 10), (6, 3), (6, 10)):
    _legs_dropped(_s, _p)
    _legs_dropped(_s, _p, True)


def _over_back_and_legs(dropped):
    def make(r):
        """Goes away over the line for 1 s, comes back, stands before it, and the legs go out of sight at once."""
        y = points((0, 0.8), (1, 0.8), (1.6, 0.66), (2.6, 0.66), (3.2, 0.8), (99, 0.8))

        def gone(t):
            return 1.0 if t > 6 else 0.0

        def height(t):  # `dropped`: at the step back only the upper half is found
            return 0.22 if gone(t) else 0.2 if dropped and 2.7 < t < 3.2 else 0.4
        return Case(Scene([Thing(lambda t: (0.5, y(t)[0] - 0.4 + height(t)),
                                 lambda t: (0.12 * (1 - 0.35 * gone(t)), height(t)))], 12), LEVEL, {})
    make.__name__ = "goes_over_and_back_" + ("unseen_legs_" if dropped else "") + "and_then_the_legs_go"
    return case(make)


_over_back_and_legs(False)
_over_back_and_legs(True)


@case
def strides_along_behind_a_parked_car(r):
    """As `walks_along_behind_a_parked_car`, but the stride makes the box wider and narrower, about twice a second."""
    u = r.uniform(0, 6)

    def left(t):
        x = 0.1 + 0.1 * t
        return max(0.0, min(0.12, x + 0.06 - 0.4, 0.65 - x + 0.06) / 0.12)
    return Case(Scene([Thing(lambda t: (0.1 + 0.1 * t, 0.78 - 0.18 * left(t)), lambda t: (
        0.065 + 0.055 * abs(math.sin(u + 6 * t)) * (1 - left(t)), 0.4 - 0.18 * left(t)))], 8), LEVEL, {})


@case
def stands_with_a_pushchair_behind_a_hedge(r):
    """For 5 s a hedge hides the lower 45% and with it the pushchair, which was half of the width."""
    left = lambda t: max(0.0, min(1.0, t - 4, 10 - t))  # noqa: E731
    return Case(Scene([Thing(lambda t: (0.5, 0.78 - 0.18 * left(t)), lambda t: (
        0.2 * (1 - 0.45 * left(t)), 0.4 - 0.18 * left(t)))], 14), LEVEL, {})


@case
def turns_with_hidden_legs(r):
    """The legs are out of sight from 4 to 14 s. Who stands there turns: the width goes up and down by 30%."""
    left, u = lambda t: max(0.0, min(1.0, t - 4, 15 - t)), r.uniform(0, 6)
    return Case(Scene([Thing(lambda t: (0.5, 0.78 - 0.18 * left(t)), lambda t: (
        0.12 * (1 - 0.2 * left(t)) * (1 + 0.3 * math.sin(u + 2 * t) * left(t)), 0.4 - 0.18 * left(t)))], 19), LEVEL, {})


def _stand_about(people, near):
    def make(r):
        """They stand on both sides of a level line for a minute, sway, and hide each other."""
        things = []
        for k in range(people):
            x, y, w, u = 0.5 + r.uniform(-0.06, 0.06), near + r.uniform(0, 0.06), r.uniform(0.3, 1), r.uniform(0, 6)
            y = 0.7 + (y if k % 2 else -y)
            things.append(Thing(lambda t, x=x, y=y, w=w, u=u: (x + 0.05 * math.sin(w * t + u), y)))
        things.sort(key=lambda thing: -thing.path(0)[1])  # who is nearer stands in front
        return Case(Scene(things, 60), LEVEL, {})
    make.__name__ = f"{people}_stand_about_{near}_from_it_1_minute"
    return case(make)


for _s in (0.02, 0.05):
    _stand_about(2, _s)
    _stand_about(4, _s)


def _walk_about(people, near, upright):
    def make(r):
        """The same, but they walk to and fro along the line, 0.3 of the picture each way."""
        things = []
        for k in range(people):
            d, w, u = near + r.uniform(0, 0.06), r.uniform(0.3, 1), r.uniform(0, 6)
            d = d if k % 2 else -d
            along = lambda t, w=w, u=u: 0.3 * math.sin(w * t + u)  # noqa: E731
            things.append(Thing((lambda t, d=d, a=along: (0.5 + d, 0.65 + a(t))) if upright else (
                lambda t, d=d, a=along: (0.5 + a(t), 0.7 + d))))
        if not upright:
            things.sort(key=lambda thing: -thing.path(0)[1])
        return Case(Scene(things, 60), UPRIGHT if upright else LEVEL, {})
    make.__name__ = f"{people}_walk_along_{'upright' if upright else 'level'}_{near}_from_it_1_minute"
    return case(make)


for _s in (0.02, 0.05):
    for _n in (2, 4):
        _walk_about(_n, _s, False)
        _walk_about(_n, _s, True)


@case
def lost_for_good_a_step_beyond(r):
    return Case(Scene([Thing(points((0, 0.1), (3, 0.53)))], 3), UPRIGHT, {})


@case
def round_the_end(r):
    return Case(Scene([Thing(across(5))], 5), [[0.5, 0.1], [0.5, 0.7]], {})


def count(things, at: list, private: list[Zone], told=True, guess=True) -> tuple[Tracker, Counter]:
    tr = Tracker(private + parse_zones([FRAME]))
    tr.guess, tr.protected = guess, frozenset(z.name for z in private) if told else None
    tr.lines.lines, tr.lines.hidden = parse_lines([{"name": "Gate", "points": at}]), private if told else None
    got: Counter = Counter()
    for now, detections in things:
        got += Counter(f"{m.track.kind} {m.action[8:]}" for m in tr.update(detections, now)
                       if m.action.startswith("crossed_"))
    return tr, got


def run(name: str, seed: int, fps: float, level: str) -> tuple[bool, bool]:
    """Whether the counts are right, and whether something was told that did not happen."""
    r = random.Random(crc32(f"{name}/{seed}/{float(fps)}/{level}".encode()))
    one = CASES[name](r)
    pictures = [(T0 + timedelta(seconds=t), [Detection(x.kind, box, 0.9) for x, box in seen])
                for t, seen in frames(one.scene, r, float(fps), level)]
    pictures.append((pictures[-1][0] + timedelta(seconds=60), []))
    got, want = count(pictures, one.at, [])[1], Counter(one.want)
    return got == want, bool(got - want)


# -- beside a protected zone ------------------------------------------------------------------------------------------
# the protected zone, where the real feet of its people are, and a line in the open, `d` away from the zone
PLACES: dict[str, tuple[list, tuple, Callable[[float], list]]] = {
    "above": ([[0, 0.3], [1, 0.3], [1, 0.6], [0, 0.6]], (0.05, 0.95, 0.4, 0.6),
              lambda d: [[0.1, 0.6 + d], [0.9, 0.6 + d]]),
    "beside": ([[0, 0.3], [0.5, 0.3], [0.5, 1], [0, 1]], (0.02, 0.5, 0.5, 0.98),
               lambda d: [[0.5 + d, 0.4], [0.5 + d, 0.98]]),
    "below": ([[0, 0.7], [1, 0.7], [1, 1], [0, 1]], (0.05, 0.95, 0.7, 0.98),
              lambda d: [[0.1, 0.7 - d], [0.9, 0.7 - d]]),
}
# what the detector finds of somebody: how much each edge shakes, and where the box ends for half of the time, for
# 1 to 6 seconds in a row: (from, to) of the height, or "side" for a third of the width at one side
WRONG: dict[str, tuple[float, object]] = {
    "edges shake 1%": (0.01, None), "edges shake 3%": (0.03, None), "edges shake 8%": (0.08, None),
    "upper body, 30-60%": (0.02, (0.3, 0.6)), "head only, 10-20%": (0.02, (0.1, 0.2)),
    "with a shadow, 120%": (0.02, (1.2, 1.2)),
    "with a reflection, 150-200%": (0.02, (1.5, 2.0)), "one side of the body": (0.02, "side"),
}


def people_inside(r: random.Random, place: str, wrong: str, near: float, seconds=20.0, fps=8, area=None):
    """1 to 3 people whose feet never leave the protected zone: they pace, cross it, or stand at its edge. In half of
    the scenes another one stands beyond the line. So nobody ever passes it."""
    shake, part = WRONG[wrong]
    x0, x1, y0, y1 = area or PLACES[place][1]
    people = []
    for _ in range(r.randint(1, 3)):
        stops, parts = [(0.0, r.uniform(x0, x1), r.uniform(y0, y1))], []
        while stops[-1][0] < seconds:
            edge = r.random() < 0.5  # half of the ways lead to the edge of the area
            x, y = r.choice((x0, x1)) if edge else r.uniform(x0, x1), r.choice((y0, y1)) if edge else r.uniform(y0, y1)
            stops += [(stops[-1][0] + r.uniform(1, 5), x, y)]
            stops += [(stops[-1][0] + r.uniform(0, 4), x, y)]
        while sum(p[0] for p in parts) < seconds:
            parts.append((r.uniform(1, 6), part if r.random() < 0.5 else None, r.random(), r.choice((0, 1))))
        people.append((r.uniform(0.06, 0.14), r.uniform(0.25, 0.5), stops, parts))
    if not area and r.random() < 0.5:
        x, y = {"above": (r.uniform(0.2, 0.8), 0.6 + near + 0.1), "beside": (0.5 + near + 0.1, r.uniform(0.6, 0.95)),
                "below": (r.uniform(0.2, 0.8), 0.7 - near - 0.1)}[place]
        people.append((0.08, 0.3, [(0.0, x, y), (99.0, x, y)], [(99.0, None, 0, 0)]))
    for k in range(int(seconds * fps)):
        t, found = k / fps, []
        for w, h, stops, parts in people:
            for (ta, xa, ya), (tb, xb, yb) in zip(stops, stops[1:], strict=False):
                if ta <= t < tb:
                    q = (t - ta) / (tb - ta)
                    x, y = xa + q * (xb - xa), ya + q * (yb - ya)
            left, since = t, 0
            while left >= parts[since][0]:
                left -= parts[since][0]
                since += 1
            _, now, much, side = parts[since]
            e = [r.gauss(0, shake) for _ in range(4)]
            x1, x2, low = x - w / 2, x + w / 2, y
            if now == "side":
                x1, x2 = (x1, x1 + w / 3) if side else (x2 - w / 3, x2)
            elif now:
                low = y - h * (1 - now[0] - much * (now[1] - now[0]))
            box = tuple(min(1.0, max(0.0, v)) for v in (x1 + e[0] * w, y - h + e[1] * h, x2 + e[2] * w, low + e[3] * h))
            if r.random() > 0.1 and box[2] > box[0] and box[3] > box[1]:
                found.append(Detection("person", box, 0.9))
        yield T0 + timedelta(seconds=t), found
    yield T0 + timedelta(seconds=seconds + 60), []


def anywhere(r: random.Random) -> tuple[list[Zone], tuple, list]:
    """A zone and a line anywhere in the picture, but not on each other: (the zone, its area, the line)."""
    while True:
        w, h = r.uniform(0.2, 1), r.uniform(0.15, 0.5)
        x, y = r.uniform(0, 1 - w), r.uniform(0.2, 1 - h)
        a, b = ((r.random(), r.uniform(0.2, 1)) for _ in range(2))
        if math.dist(a, b) >= 0.25 and not any(
                x <= a[0] + k / 50 * (b[0] - a[0]) <= x + w and y <= a[1] + k / 50 * (b[1] - a[1]) <= y + h
                for k in range(51)):
            return parse_zones([{"name": "Private", "polygon": [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]}]), (
                x, x + w, y, y + h), [list(a), list(b)]


def somebody_in_the_open(place: str, d: float, r: random.Random, fps=8, seconds=5):
    """One person whose feet pass the line from just outside the zone, or the other way round, with easy boxes."""
    x, y = r.uniform(0.2, 0.8), r.uniform(0.55, 0.9)
    (ax, ay), (bx, by) = {"above": ((x, 0.61), (x, 0.99)), "beside": ((0.51, y), (0.99, y)),
                          "below": ((x, 0.69), (x, 0.32))}[place]
    back = r.random() < 0.5
    for k in range(seconds * fps):
        q, (w, h) = k / (seconds * fps), (0.08, 0.3)
        q = 1 - q if back else q
        e = [r.gauss(0, 0.02) for _ in range(4)]
        fx, fy = ax + q * (bx - ax), ay + q * (by - ay)
        box = (fx - w / 2 + e[0] * w, max(0.0, fy - h + e[1] * h), fx + w / 2 + e[2] * w, min(1.0, fy + e[3] * h))
        yield T0 + timedelta(seconds=k / fps), [Detection("person", box, 0.9)] if r.random() > 0.05 else []
    yield T0 + timedelta(seconds=60), []


def beside_hidden(runs: int) -> None:
    print(f"Crossings told in {runs} scenes of 20 s in which nobody passes the line: the real feet of 1 to 3 people\n"
          "never leave a protected zone beside it. The line is 0.02 to 0.2 away from the zone.\n"
          "rule: as built. foot: only a foot that is in the zone itself is left out. all: nothing is left out.\n")
    print(f"{'zone is':10}{'what is found':28}{'rule':>6}{'foot':>6}{'all':>6}")
    rules = {"rule": lines.maybe_in, "all": lambda zones, box: False,
             "foot": lambda zones, box: any(z.contains((box[0] + box[2]) / 2, box[3]) for z in zones)}
    sums: Counter = Counter()
    try:
        for place, (polygon, _, at) in PLACES.items():
            private = parse_zones([{"name": "Private", "polygon": polygon}])
            for wrong in WRONG:
                told: Counter = Counter()
                for n in range(runs):
                    r = random.Random(crc32(f"{place}/{wrong}/{n}".encode()))
                    d = r.uniform(0.02, 0.2)
                    pictures = list(people_inside(r, place, wrong, d))
                    for name, rule in rules.items():
                        lines.maybe_in = rule
                        told[name] += count(pictures, at(d), private, guess=False)[1].total()
                sums += told
                print(f"{place:10}{wrong:28}{told['rule']:6}{told['foot']:6}{told['all']:6}", flush=True)
        for wrong in WRONG:
            told = Counter()
            for n in range(4 * runs):
                r = random.Random(crc32(f"anywhere/{wrong}/{n}".encode()))
                private, area, at = anywhere(r)
                pictures = list(people_inside(r, "", wrong, 0, area=area))
                for name, rule in rules.items():
                    lines.maybe_in = rule
                    told[name] += count(pictures, at, private, guess=False)[1].total()
            sums += told
            print(f"{'anywhere*':10}{wrong:28}{told['rule']:6}{told['foot']:6}{told['all']:6}", flush=True)
    finally:
        lines.maybe_in = rules["rule"]
    print(f"* {4 * runs} scenes each with a zone and a line at random places")
    print(f"{'all':38}{sums['rule']:6}{sums['foot']:6}{sums['all']:6}")
    print("\nThe price: somebody passes the line in the open, on a way that begins or ends just outside the zone. Right"
          "\ncounts in percent, by the distance of the line from the zone; in brackets with no protected zone.\n")
    print(f"{'zone is':10}" + "".join(f"{d:>12}" for d in (0.05, 0.1, 0.15, 0.2)))
    for place, (polygon, _, at) in PLACES.items():
        private, cells = parse_zones([{"name": "Private", "polygon": polygon}]), []
        for d in (0.05, 0.1, 0.15, 0.2):
            right = [100 * sum(count(somebody_in_the_open(place, d, random.Random(n)), at(d), zones,
                                     guess=not zones)[1].total() == 1 for n in range(runs)) / runs
                     for zones in (private, [])]
            cells.append(f"{right[0]:.0f} ({right[1]:.0f})")
        print(f"{place:10}" + "".join(f"{c:>12}" for c in cells))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--runs", type=int, default=40)
    p.add_argument("--fps", type=float, nargs="+", default=[8, 5])
    p.add_argument("--case", nargs="+", choices=list(CASES), default=list(CASES))
    p.add_argument("--hidden", action="store_true", help="people beside a protected zone instead")
    a = p.parse_args()
    if a.hidden:
        beside_hidden(a.runs)
        return
    print(f"Share of {a.runs} runs with exactly the right counts / with a passage told that did not happen, in percent."
          "\neasy: boxes shake by 2%, 5% are missing; hard: 5% and 15%. 10 minutes: a tenth of the runs.\n")
    print(f"{'case':54}" + "".join(f"{f'{f:g} fps {level}':>14}" for f in a.fps for level in ("easy", "hard")))
    for name in a.case:
        runs = max(1, a.runs // 10) if "10_minutes" in name else a.runs
        cells = []
        for f in a.fps:
            for level in ("easy", "hard"):
                right, false = zip(*(run(name, n, f, level) for n in range(runs)), strict=True)
                cells.append(f"{100 * sum(right) / runs:.0f} / {100 * sum(false) / runs:.0f}")
        print(f"{name:54}" + "".join(f"{c:>14}" for c in cells), flush=True)


if __name__ == "__main__":
    main()
