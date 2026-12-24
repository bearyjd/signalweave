"""Greedy IoU tracker and zone entry/exit logic. Track ids are random per visit and carry no
identity: a vehicle that leaves and returns is a new track."""
from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import datetime

from signalweave_sdk import seconds_since

from .detector import Detection
from .zones import Zone, near, reaches, touches

LOWEST = 1 - 1e-6  # just above the lower edge of the picture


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
    guessed: bool = False  # the feet were not seen in every sighting that led to the zone, nor for long enough since
    unsure: bool = False  # the feet were cut off in one of the sightings that count for the next zone
    seen_in: set[str] = field(default_factory=set, repr=False)  # every zone in which the feet were seen
    sure_zone: str | None = None  # where the feet were seen last, how often in a row, and since when
    sure_hits: int = 0
    sure_since: datetime | None = None

    @property
    def cut(self) -> bool:
        """Whether the lower edge of the picture cuts the box off, so that nobody knows where the feet are."""
        return self.box[3] >= 1

    @property
    def foot(self) -> tuple[float, float]:
        """The middle of the lower edge of the box, always inside the picture: a box that the picture cuts off ends at
        exactly 1.0, on the edge itself, which no zone contains."""
        return (self.box[0] + self.box[2]) / 2, min(self.box[3], LOWEST)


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
    second nothing changes. `hit_period_s = 0` counts frames only."""

    SPAN_SLACK = 0.9

    def __init__(self, zones: list[Zone], *, min_hits: int = 3, max_age_s: float = 5.0,
                 min_iou: float = 0.2, margin: float = 0.02, hit_period_s: float = 1.0):
        self.zones, self.min_hits, self.max_age_s, self.min_iou = zones, min_hits, max_age_s, min_iou
        self.hit_period_s = hit_period_s
        self.min_span_s = max(0, min_hits - 1) * hit_period_s * self.SPAN_SLACK
        self.margin = margin
        self.protected: frozenset[str] = frozenset()  # zones that are not to be reported: the camera sets them
        self.tracks: list[Track] = []

    def _zone_of(self, t: Track) -> str | None:
        x, y = t.foot
        if t.cut:  # the feet are somewhere below: any zone that reaches the last bit above the edge may have them
            hit = next((i for i, z in enumerate(self.zones) if reaches(z, x, y - self.margin, y)), None)
            if hit is not None and not t.guessed and t.seen_in - {self.zones[hit].name}:
                hit = None  # the feet were seen in another zone: no guess takes the track out of it
            # A track that was lost begins again and does not know where the feet were seen. So whoever may be in a
            # protected zone is never guessed into another one, even if that means that somebody is not counted.
            if hit is not None and self.zones[hit].name not in self.protected and any(
                    z.name in self.protected and touches(z, t.box, self.margin) for z in self.zones):
                hit = None
        else:
            hit = next((i for i, z in enumerate(self.zones) if z.contains(x, y)), None)
        # its zone, if the feet are in it or within the margin; several polygons may share the name
        current = next((i for i, z in enumerate(self.zones)
                        if z.name == t.zone and near(z, x, y, self.margin)), None)
        # the margin never holds a track back from a zone listed earlier (nested or overlapping zones). But while the
        # feet are cut off, a zone in which they were seen holds before all others; a guess gives way as usual.
        if current is not None and (hit is None or hit >= current or (t.cut and not t.guessed)):
            return t.zone
        return None if hit is None else self.zones[hit].name

    def _confirmed(self, t: Track) -> bool:
        """Seen `min_hits` times, over at least the minimum span."""
        return t.hits >= self.min_hits and seconds_since(t.last_seen, t.first_seen) >= self.min_span_s

    def _seen_in(self, t: Track, now: datetime) -> str | None:
        """The zone in which the feet were seen, without a break for as long as a change takes, up to now."""
        at = None if t.cut else next((z.name for z in self.zones if z.contains(*t.foot)), None)
        if at is not None:
            t.seen_in.add(at)
        if at is None or at != t.sure_zone:
            t.sure_zone, t.sure_hits, t.sure_since = at, 0, now
        t.sure_hits += 1
        steady = t.sure_hits >= self.min_hits and seconds_since(now, t.sure_since) >= self.min_span_s
        return at if steady else None

    def _settled_zone(self, t: Track, now: datetime) -> str | None:
        """The zone to report, after debouncing."""
        certain = self._seen_in(t, now)
        t.guessed = t.guessed and certain != t.zone
        if t.guessed and certain is not None and t.confirmed:  # the margin holds no guess against what was seen
            t.candidate, t.candidate_hits, t.candidate_since, t.unsure = None, 0, None, False
            return certain
        seen = self._zone_of(t)
        # a track born in a zone is already guarded by min_hits: all its sightings count for the first zone
        first_entry = t.zone is None and t.entered is None and not t.confirmed
        t.unsure = t.cut or (t.unsure and (first_entry or seen == t.candidate))
        if seen == t.zone:
            t.candidate, t.candidate_hits, t.candidate_since = None, 0, None
            return t.zone
        if seen == t.candidate and t.candidate_since is not None:
            t.candidate_hits += 1
        else:
            t.candidate_hits, t.candidate_since = 1, now
        t.candidate = seen
        t.unsure = t.unsure and certain != seen
        steady = t.candidate_hits >= self.min_hits and seconds_since(now, t.candidate_since) >= self.min_span_s
        return seen if first_entry or steady else t.zone

    def update(self, detections: list[Detection], now: datetime) -> list[Transition]:
        pairs = sorted(((iou(t.box, d.box), i, j) for i, t in enumerate(self.tracks)
                        for j, d in enumerate(detections) if t.kind == d.kind), reverse=True)
        used_t: set[int] = set()
        used_d: set[int] = set()
        for score, i, j in pairs:
            if score < self.min_iou or i in used_t or j in used_d:
                continue
            used_t.add(i)
            used_d.add(j)
            t, d = self.tracks[i], detections[j]
            t.box, t.last_seen, t.hits = d.box, now, t.hits + 1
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
                t.zone, t.guessed = zone, t.unsure and zone is not None
            t.confirmed = t.confirmed or self._confirmed(t)
            if not expired:
                keep.append(t)
        self.tracks = keep
        return out
