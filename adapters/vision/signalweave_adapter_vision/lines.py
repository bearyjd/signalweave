"""Counting at a line, with direction (ADR-0038, EXPERIMENTAL): when somebody passed it, and which way.

A track counts when it was settled on one side of the line, went through it between its two ends, and settled on the
other side. Everything here is held in memory with the track and goes with it. In doubt nothing is counted: not where
the feet are not in the picture, and not where they could be in a hidden place (`Counter.hidden`)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from math import hypot
from typing import TYPE_CHECKING, Any, NamedTuple

from signalweave_events.commands import LINES_RULE, lines_ok
from signalweave_sdk import seconds_since

from .coverage import box_masked
from .zones import Zone

if TYPE_CHECKING:
    from .tracker import Track

KINDS = ("person", "vehicle", "animal")  # a package does not walk, and nobody knows what a motion box is
BAND = 0.15  # of the box: this near to the line, nobody is clearly on one side of it
BAND_MIN, BAND_MAX = 0.01, 0.08
FIRST = 3  # clear sightings that tell on which side a track began
FEET = 0.1  # of the height of the box: the lower edge that was found may be this much too low
LEGS = 0.25  # a box that grows or shrinks by this much from one sighting to the next lost or found its legs
END = 1e-9  # the ends belong to the line, whatever the arithmetic leaves of them

Point = tuple[float, float]


@dataclass(frozen=True)
class Line:
    """"In" is on the right hand of whoever goes from `start` to `end` in the picture."""
    name: str
    start: Point
    end: Point

    def beside(self, p: Point) -> float:
        """How far `p` is from the endless line: above 0 on the "in" side."""
        (x1, y1), (x2, y2) = self.start, self.end
        return ((x2 - x1) * (p[1] - y1) - (y2 - y1) * (p[0] - x1)) / hypot(x2 - x1, y2 - y1)

    def between(self, a: Point, b: Point) -> bool:
        """Whether the straight way from `a` to `b`, which are on different sides, meets it between its ends."""
        (x1, y1), (x2, y2) = self.start, self.end
        there = self.beside(a) / (self.beside(a) - self.beside(b))
        x, y = a[0] + there * (b[0] - a[0]), a[1] + there * (b[1] - a[1])
        along = ((x - x1) * (x2 - x1) + (y - y1) * (y2 - y1)) / ((x2 - x1) ** 2 + (y2 - y1) ** 2)
        return -END <= along <= 1 + END

    def band(self, box: tuple[float, float, float, float]) -> float:
        """A big box shakes more than a small one, and only what it shakes across the line matters."""
        (x1, y1), (x2, y2) = self.start, self.end
        across = (abs(y2 - y1) * (box[2] - box[0]) + abs(x2 - x1) * (box[3] - box[1])) / hypot(x2 - x1, y2 - y1)
        return min(BAND_MAX, max(BAND_MIN, BAND * across))


class Crossing(NamedTuple):
    line: str
    way: str  # crossed_in | crossed_out
    at: datetime


@dataclass
class _Side:
    settled: bool | None = None  # True: in. None: not known yet
    next: bool | None = None  # clearly there since `since`, `hits` times in a row
    hits: int = 0
    since: datetime | None = None
    through: datetime | None = None  # when it went through the line, if it did so when it last changed sides


@dataclass
class Walk:
    """What is known of one track: where its feet were seen last, and how it stands to each line."""
    foot: Point
    box: tuple[float, float, float, float]
    at: datetime
    sides: dict[Line, _Side] = field(default_factory=dict)


def parse_lines(specs: Any) -> list[Line]:
    if not lines_ok(specs):
        raise ValueError(LINES_RULE)
    return [Line(s["name"], *((float(x), float(y)) for x, y in s["points"])) for s in specs]


def _touches(a: Point, b: Point, zone: Zone) -> bool:
    """Whether the straight way from `a` to `b` meets the edge of the zone. It errs towards yes."""
    def turn(p: Point, q: Point, r: Point) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    def apart(c: Point, d: Point) -> bool:
        return any(max(a[i], b[i]) < min(c[i], d[i]) or max(c[i], d[i]) < min(a[i], b[i]) for i in (0, 1))

    pts = zone.polygon
    return any(not apart(c, d) and turn(a, b, c) * turn(a, b, d) <= 0 and turn(c, d, a) * turn(c, d, b) <= 0
               for c, d in zip(pts, pts[1:] + pts[:1], strict=True))


def _only_legs(line: Line, walk: Walk, box: tuple[float, float, float, float], foot: Point) -> bool:
    """Whether the lower edge of the box went over the line without the object: its legs came into sight, or went out of
    it. Then the box has another height, and by its upper edge it is still on the same side."""
    was, height = walk.box[3] - walk.box[1], box[3] - box[1]
    if abs(height - was) < LEGS * max(height, was):
        return False
    return (line.beside((foot[0], walk.foot[1] + box[1] - walk.box[1])) > 0) == (line.beside(walk.foot) > 0)


def maybe_in(hidden: list[Zone], box: tuple[float, float, float, float]) -> bool:
    """Whether the feet may be in one of these places. The lower edge of the box is not always at the feet: it shakes,
    and of somebody whose legs are not seen it is somewhere above them. So this looks from a little above the edge down
    to the end of the picture, as wide as the box."""
    x1, y1, x2, y2 = box
    return bool(hidden) and box_masked(hidden, (x1, y2 - FEET * (y2 - y1), x2, max(1.0, y2)))


class Counter:
    """The lines of one camera. `min_hits`, `min_span_s` and `max_age_s` are those of the tracker."""

    def __init__(self, lines: list[Line], *, min_hits: int, min_span_s: float, max_age_s: float):
        self.lines = lines
        self.min_hits, self.min_span_s, self.max_age_s = min_hits, min_span_s, max_age_s
        # The masks, and the zones that are not to be reported. None: nobody has said which, so nothing counts.
        self.hidden: list[Zone] | None = None

    def touches_hidden(self) -> bool:
        """Whether part of a line is where nobody is counted."""
        def place(line: Line) -> tuple[float, float, float, float]:
            (x1, y1), (x2, y2) = line.start, line.end
            return min(x1, x2), min(y1, y2), max(x1, x2), min(y1, y2)

        return any(maybe_in(self.hidden or [], place(line)) for line in self.lines)

    def look(self, t: Track, now: datetime, ended: bool = False) -> list[Crossing]:
        """The passages that this sighting of the track, or its end, settles."""
        if not self.lines or self.hidden is None or t.kind not in KINDS:
            return []
        if ended:  # somebody who leaves quickly is not seen for long on the other side: once is enough then
            walk, t.walk = t.walk, None
            return [self._over(line, side) for line, side in walk.sides.items()
                    if line in self.lines and side.settled is not None and side.hits and side.through] if (
                walk and t.confirmed) else []
        if t.last_seen != now or t.cut:  # below the picture, nobody knows where the feet are
            return []
        if maybe_in(self.hidden, t.box):
            t.walk = None
            return []
        walk, foot = t.walk, t.foot
        if walk:
            quiet = seconds_since(now, walk.at)
            if quiet == float("inf"):  # the clock stepped back
                for side in walk.sides.values():
                    side.hits, side.through = 0, side.through and now
            elif quiet > self.max_age_s or any(_touches(walk.foot, foot, z) for z in self.hidden):
                walk = None  # nobody knows which way it went, or it went through a hidden place
        before = walk.sides if walk else {}
        t.walk = Walk(foot, t.box, now, {line: before.get(line) or _Side() for line in self.lines})
        out = []
        for line, side in t.walk.sides.items():
            if walk and (line.beside(walk.foot) > 0) != (line.beside(foot) > 0):
                went = line.between(walk.foot, foot) and not _only_legs(line, walk, t.box, foot)
                side.through = now if went else None
            if self._settles(side, line.beside(foot), line.band(t.box), now):
                if side.settled is not None and side.through:
                    out.append(self._over(line, side))
                side.settled, side.hits, side.through = side.next, 0, None
        return out

    def _settles(self, side: _Side, away: float, band: float, now: datetime) -> bool:
        there = away > 0
        if abs(away) < band or there == side.settled:
            side.hits = 0
            return False
        if not side.hits or there != side.next:
            side.next, side.hits, side.since = there, 0, now
        side.hits += 1
        if side.settled is None:
            return side.hits >= FIRST
        return side.hits >= self.min_hits and seconds_since(now, side.since) >= self.min_span_s

    @staticmethod
    def _over(line: Line, side: _Side) -> Crossing:
        return Crossing(line.name, "crossed_in" if side.next else "crossed_out", side.through)  # type: ignore[arg-type]
