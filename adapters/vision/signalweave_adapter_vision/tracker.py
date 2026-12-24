"""Greedy IoU tracker and zone entry/exit logic. Track ids are random per visit and carry no
identity: a vehicle that leaves and returns is a new track."""
from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import datetime

from signalweave_sdk import seconds_since

from .detector import Detection
from .zones import Zone, near

AHEAD_S = 1.0  # a box is moved on by its speed for at most this long
GUESS_S = 1.5  # not seen for longer than this: only the last box counts
MIN_STEP_S = 0.02  # two pictures closer together than this say nothing about speed


def iou(a, b) -> float:
    x1, y1, x2, y2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


@dataclass
class Track:
    kind: str
    box: tuple[float, float, float, float]
    first_seen: datetime
    last_seen: datetime
    category: str | None = None
    color: str | None = None
    score: float = 0.0
    hits: int = 1
    track_id: str = field(default_factory=lambda: "t" + secrets.token_hex(4))
    zone: str | None = None
    entered: datetime | None = None
    origin: tuple[float, float] = (0.0, 0.0)
    candidate: str | None = None  # a different zone seen, not yet for long enough
    candidate_hits: int = 0
    candidate_since: datetime | None = None
    confirmed: bool = False  # has had `min_hits` sightings over at least the minimum span
    speed: tuple[float, float] | None = field(default=None, repr=False)  # a second; only to pair boxes, never sent

    def ahead(self, seconds: float) -> tuple[float, float, float, float]:
        """Where the box would be by now if the object went on as before. Only for a track that has a speed."""
        dx, dy = (v * seconds for v in self.speed)
        return self.box[0] + dx, self.box[1] + dy, self.box[2] + dx, self.box[3] + dy

    def move(self, box: tuple[float, float, float, float], seconds: float) -> None:
        """Take the next box. The speed is the mean of the old one and this step. Too short a time, or a clock that
        stepped back, says nothing about it."""
        if MIN_STEP_S <= seconds < float("inf"):
            step = [(box[k] + box[k + 2] - self.box[k] - self.box[k + 2]) / 2 / seconds for k in (0, 1)]
            old = self.speed or step
            self.speed = (old[0] + step[0]) / 2, (old[1] + step[1]) / 2
        self.box = box

    @property
    def foot(self) -> tuple[float, float]:
        return (self.box[0] + self.box[2]) / 2, self.box[3]


@dataclass(frozen=True)
class Transition:
    action: str  # entered | exited
    track: Track
    zone: str
    at: datetime
    dwell_s: float | None = None
    direction: str = "stationary"


def direction(origin, now) -> str:
    dx, dy = now[0] - origin[0], now[1] - origin[1]
    if max(abs(dx), abs(dy)) < 0.05:
        return "stationary"
    if abs(dx) >= abs(dy):
        return "right" if dx > 0 else "left"
    return "down" if dy > 0 else "up"


class Tracker:
    """Boxes are normalised. `min_hits` suppresses one-frame false positives; a track is kept for
    `max_age_s` without detections so brief occlusion does not look like leaving. To change zone, the
    object must be more than `margin` outside its current one for `min_hits` frames in a row, so box
    jitter on a boundary does not count as repeated arrivals.

    `min_hits` frames are also required to span time: they were once one a second (`hit_period_s`), so
    `min_hits` sightings must cover at least `(min_hits - 1) * hit_period_s` seconds (less SPAN_SLACK for
    timing jitter). A faster camera therefore confirms after the same time, not sooner; at one frame a
    second nothing changes. `hit_period_s = 0` counts frames only.

    A detection goes to the track it overlaps best: with its last box, or with that box moved on by the
    track's own speed, so that somebody who passes sideways is not lost (ADR-0036)."""

    SPAN_SLACK = 0.9

    def __init__(self, zones: list[Zone], *, min_hits: int = 3, max_age_s: float = 5.0,
                 min_iou: float = 0.2, margin: float = 0.02, hit_period_s: float = 1.0):
        self.zones, self.min_hits, self.max_age_s, self.min_iou = zones, min_hits, max_age_s, min_iou
        self.hit_period_s = hit_period_s
        self.min_span_s = max(0, min_hits - 1) * hit_period_s * self.SPAN_SLACK
        self.margin = margin
        self.tracks: list[Track] = []

    def _zone_of(self, t: Track) -> str | None:
        hit = next((i for i, z in enumerate(self.zones) if z.contains(*t.foot)), None)
        current = next((i for i, z in enumerate(self.zones) if z.name == t.zone), None)
        # the margin never holds a track back from a zone listed earlier (nested or overlapping zones)
        if (current is not None and (hit is None or hit >= current)
                and near(self.zones[current], *t.foot, self.margin)):
            return t.zone
        return None if hit is None else self.zones[hit].name

    def _confirmed(self, t: Track) -> bool:
        """Seen `min_hits` times, over at least the minimum span."""
        return t.hits >= self.min_hits and seconds_since(t.last_seen, t.first_seen) >= self.min_span_s

    def _settled_zone(self, t: Track, now: datetime) -> str | None:
        """The zone to report, after debouncing."""
        seen = self._zone_of(t)
        if seen == t.zone:
            t.candidate, t.candidate_hits, t.candidate_since = None, 0, None
            return t.zone
        if seen == t.candidate and t.candidate_since is not None:
            t.candidate_hits += 1
        else:
            t.candidate_hits, t.candidate_since = 1, now
        t.candidate = seen
        # a track born in a zone is already guarded by min_hits
        first_entry = t.zone is None and t.entered is None and not t.confirmed
        steady = t.candidate_hits >= self.min_hits and seconds_since(now, t.candidate_since) >= self.min_span_s
        return seen if first_entry or steady else t.zone

    def _pairs(self, detections: list[Detection], now: datetime) -> list[tuple[int, int]]:
        """Which track goes on with which detection: the best overlap first, each used once."""
        found = []
        for i, t in enumerate(self.tracks):
            quiet = seconds_since(now, t.last_seen)
            ahead = t.ahead(min(quiet, AHEAD_S)) if t.speed and quiet <= GUESS_S else None
            for j, d in enumerate(detections):
                if t.kind == d.kind:
                    score = iou(t.box, d.box)
                    if ahead:
                        score = max(score, iou(ahead, d.box))
                    if score >= self.min_iou:
                        found.append((score, i, j))
        pairs: list[tuple[int, int]] = []
        used_t: set[int] = set()
        used_d: set[int] = set()
        for _, i, j in sorted(found, reverse=True):
            if i not in used_t and j not in used_d:
                used_t.add(i)
                used_d.add(j)
                pairs.append((i, j))
        return pairs

    def update(self, detections: list[Detection], now: datetime) -> list[Transition]:
        pairs = self._pairs(detections, now)
        used_d = {j for _, j in pairs}
        for i, j in pairs:
            t, d = self.tracks[i], detections[j]
            t.move(d.box, seconds_since(now, t.last_seen))
            t.last_seen, t.hits = now, t.hits + 1
            if d.score >= t.score:  # keep the attributes from the clearest view
                t.score, t.category, t.color = d.score, d.category, d.color
        for j, d in enumerate(detections):
            if j not in used_d:
                t = Track(d.kind, d.box, now, now, d.category, d.color, d.score)
                t.origin = t.foot
                self.tracks.append(t)

        out: list[Transition] = []
        keep: list[Track] = []
        for t in self.tracks:
            quiet = seconds_since(now, t.last_seen)
            if quiet == float("inf"):  # clock stepped back: restart this track's timers
                t.last_seen, quiet = now, 0.0
                t.entered = min(t.entered, now) if t.entered else None
            expired = quiet > self.max_age_s
            if expired:
                zone = None
            else:  # only frames that actually show the object count towards a zone change
                zone = self._settled_zone(t, now) if t.last_seen == now else t.zone
            if self._confirmed(t) and zone != t.zone:
                if t.zone:
                    left_at = t.last_seen if expired else now
                    out.append(Transition("exited", t, t.zone, left_at,
                                          (left_at - t.entered).total_seconds(), direction(t.origin, t.foot)))
                if zone:
                    t.entered = now
                    out.append(Transition("entered", t, zone, now, direction=direction(t.origin, t.foot)))
                t.zone = zone
            t.confirmed = t.confirmed or self._confirmed(t)
            if not expired:
                keep.append(t)
        self.tracks = keep
        return out
