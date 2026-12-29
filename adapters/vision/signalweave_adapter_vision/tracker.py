"""Greedy IoU tracker and zone entry/exit logic. Track ids are random per visit and carry no
identity: a vehicle that leaves and returns is a new track."""
from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from signalweave_sdk import Reason, seconds_since

from .detector import Detection
from .lines import Counter, Walk
from .zones import Zone, near, reaches

log = logging.getLogger("signalweave.camera")
LOWEST = 1 - 1e-6  # just above the lower edge of the picture
AHEAD_S = 1.0  # a box is moved on by its speed for at most this long
GUESS_S = 1.5  # not seen for longer than this: only the last box counts
MIN_STEP_S = 0.1  # speed is measured over at least this long: a shaking box in quick pictures looks fast
BRISK = 0.25  # this many box sizes a second is walking on
STEADY_S = 2.0  # taken over about this long, or swaying on the spot would look like it
GONE_S = 0.7  # one who walked, and was not seen for this long, may have gone through a door
WAIT_S = 1.0  # who then stays at the same place for this long is the same one
FAULTS = 3  # pictures in a row that cannot be handled: from then on it is a fault of the sensor
LOG_EVERY_S = 600.0
PROOF = 0.25  # a guess is judged by the way once the object went, or should have gone, this share of its box


def iou(a, b) -> float:
    x1, y1, x2, y2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _gone(a, b) -> tuple[float, float]:
    """How far the middle of a box went."""
    return (b[0] + b[2] - a[0] - a[2]) / 2, (b[1] + b[3] - a[1] - a[3]) / 2


def _new(d: Detection, now: datetime, track_id: str | None = None) -> Track:
    t = Track(d.kind, d.box, now, now, d.category, d.color, d.score, mark=(d.box, now), clothing=d.clothing)
    t.origin, t.track_id = t.foot, track_id or t.track_id
    return t


def _in_boxes(way, box) -> tuple[float, float]:
    """A way in widths and heights of a box, or height would outweigh width."""
    return way[0] / (box[2] - box[0]), way[1] / (box[3] - box[1])


@dataclass(eq=False)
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
    speed: tuple[float, float] | None = field(default=None, repr=False)  # a second; only to pair boxes, never sent
    pace: tuple[float, float] = field(default=(0.0, 0.0), repr=False)  # the same, but slow to follow
    mark: tuple[tuple[float, float, float, float], datetime] | None = field(default=None, repr=False)  # speed since
    after: Track | None = field(default=None, repr=False)  # perhaps the same object as this track: not yet known
    still: bool = field(default=False, repr=False)  # found at the last box of `after`, not where that one was going
    stayed: Track | None = field(default=None, repr=False)  # who is `after`, if this one ahead of it is not
    seen: list[tuple[Detection, datetime]] | None = field(default=None, repr=False)  # kept till it is known; none told
    walk: Walk | None = field(default=None, repr=False)  # how it stands to the lines of the camera

    clothing: tuple[str, str] | None = None

    def ahead(self, seconds: float) -> tuple[float, float, float, float]:
        """Where the box would be by now if the object went on as before. Only for a track that has a speed."""
        dx, dy = (v * seconds for v in self.speed)
        return self.box[0] + dx, self.box[1] + dy, self.box[2] + dx, self.box[3] + dy

    def see(self, d: Detection, now: datetime) -> None:
        """Take the next box. The speed is the mean of the old one and this step. A clock that stepped back says
        nothing about it."""
        box, since = self.mark or (self.box, self.last_seen)
        seconds = seconds_since(now, since)
        if MIN_STEP_S <= seconds < float("inf"):
            step = [v / seconds for v in _gone(box, d.box)]
            old = self.speed or step
            self.speed = (old[0] + step[0]) / 2, (old[1] + step[1]) / 2
            k = min(1.0, seconds / STEADY_S)
            self.pace = self.pace[0] + k * (step[0] - self.pace[0]), self.pace[1] + k * (step[1] - self.pace[1])
        if seconds >= MIN_STEP_S:
            self.mark = d.box, now
        self.box, self.last_seen, self.hits = d.box, now, self.hits + 1
        if self.seen is not None:
            self.seen.append((d, now))
        if d.score >= self.score:  # keep the attributes from the clearest view
            self.clothing = d.clothing
            self.score, self.category, self.color = d.score, d.category, d.color

    def brisk(self) -> bool:
        return self.speed is not None and max(abs(v) for v in _in_boxes(self.pace, self.box)) > BRISK

    def goes_on(self, now: datetime) -> bool | None:
        """Is this the object of the track `after`? Found where that one's speed led: if it also moves on like that.
        Found at its last box: if it stays there, or leaves the way that one was going; who turns round came out where
        the other went in. None: too early to say."""
        start = self.seen[0][0].box
        way = _in_boxes(self.after.pace if self.still else self.after.speed, start)
        gone = _in_boxes(_gone(start, self.box), start)
        if self.still:
            if max(abs(v) for v in gone) > PROOF:
                return gone[0] * way[0] + gone[1] * way[1] > 0
            return True if seconds_since(now, self.first_seen) >= WAIT_S else None
        square, seconds = way[0] ** 2 + way[1] ** 2, seconds_since(now, self.first_seen)
        if square * seconds ** 2 < PROOF ** 2:
            return None
        return gone[0] * way[0] + gone[1] * way[1] >= square * seconds / 2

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
    action: str  # entered | exited | crossed_in | crossed_out
    track: Track
    zone: str  # or the line
    at: datetime
    dwell_s: float | None = None
    direction: str = "stationary"
    view: Detection | None = None  # what the track looked like then: by now it may be further on


def _dwell(entered: datetime | None, left: datetime) -> float | None:
    """Seconds in the zone, or None if not known: the clock was set back in between (a step of up to a second, as of
    a clock that is kept right, counts as no time)."""
    seconds = seconds_since(left, entered)
    return None if seconds == float("inf") else seconds


def direction(origin, now) -> str:
    first, last = (1.0 if y >= LOWEST else y for y in (origin[1], now[1]))  # `foot` stops just above the edge
    dx, dy = now[0] - origin[0], last - first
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
        # Off for a camera with a zone that is not to be reported (the camera sets it). Then nobody whose feet are cut
        # off is given a zone, and tracks are paired by the last box only: a guess, or a track that lives longer thanks
        # to its speed, could tell of somebody in there under the name of the zone beside it.
        self.guess = True
        # The names of those zones. None: nobody has said, so that every zone may be one.
        self.protected: frozenset[str] | None = None
        self.lines = Counter([], min_hits=min_hits, min_span_s=self.min_span_s, max_age_s=max_age_s)
        self.tracks: list[Track] = []
        self.faults = 0  # in a row
        self._logged: float | None = None
        self._looked: datetime | None = None  # the time of the picture before this one

    def _zone_of(self, t: Track) -> str | None:
        x, y = t.foot if self.guess else (t.foot[0], t.box[3])  # without guesses all is as it was before them
        if t.cut:  # the feet are somewhere below: any zone that reaches the last bit above the edge may have them
            hit = next((i for i, z in enumerate(self.zones) if self.guess and reaches(z, x, y - self.margin, y)), None)
            if hit is not None and not t.guessed and t.seen_in - {self.zones[hit].name}:
                hit = None  # the feet were seen in another zone: no guess takes the track out of it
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

    def _note(self, t: Track) -> str | None:
        """Where the feet are seen now, and that they were."""
        at = None if t.cut else next((z.name for z in self.zones if z.contains(*t.foot)), None)
        if at is not None:
            t.seen_in.add(at)
        return at

    def _seen_in(self, t: Track, now: datetime) -> str | None:
        """The zone in which the feet were seen, without a break for as long as a change takes, up to now."""
        at = self._note(t)
        if at is None or at != t.sure_zone:
            t.sure_zone, t.sure_hits, t.sure_since = at, 0, now
        t.sure_hits += 1
        steady = t.sure_hits >= self.min_hits and seconds_since(now, t.sure_since) >= self.min_span_s
        return at if steady else None

    def _settled_zone(self, t: Track, now: datetime) -> str | None:
        """The zone to report, after debouncing."""
        certain = self._seen_in(t, now)
        t.guessed = self.guess and t.guessed and certain != t.zone
        if t.guessed and certain is not None and t.confirmed:  # the margin holds no guess against what was seen
            t.candidate, t.candidate_hits, t.candidate_since, t.unsure = None, 0, None, False
            return certain
        seen = self._zone_of(t)
        # a track born in a zone is already guarded by min_hits: all its sightings count for the first zone
        first_entry = t.zone is None and t.entered is None and not t.confirmed
        t.unsure = self.guess and t.cut or (t.unsure and (first_entry or seen == t.candidate))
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
        # The last sighting alone is not enough for a zone if the feet were seen in a protected one too: one shaken box
        # would tell of somebody in there. Into the protected one it is: its margin then holds the track.
        others = t.seen_in - {seen} if self.protected is None else t.seen_in & self.protected
        mixed = not self.guess and bool(others) and seen not in (self.protected or ())
        return seen if steady or first_entry and not mixed else t.zone

    def _pairs(self, detections: list[Detection], now: datetime) -> list[tuple[int, int, str]]:
        """Which track goes on with which detection: the best overlap first, each used once. And why, if it is only
        a guess: `ahead`, nothing but the way it was going speaks for it; `still`, it walked, is gone for a while, and
        somebody is where it was last. That comes last: it may be one who has a track and walks past there."""
        found = []
        waiting = {id(t.after) for t in self.tracks if t.after}  # takes no box until it is known which one is its own
        for i, t in enumerate(self.tracks):
            if id(t) in waiting:
                continue
            quiet = seconds_since(now, t.last_seen)
            # by the pictures without it: a clock that was set ahead, or a stream that stopped, is no absence
            gone = self.guess and t.brisk() and seconds_since(self._looked or now, t.last_seen) >= GONE_S
            ahead = t.ahead(min(quiet, AHEAD_S)) if self.guess and t.speed and quiet <= GUESS_S else None
            for j, d in enumerate(detections):
                if t.kind == d.kind:
                    last = score = iou(t.box, d.box)
                    if ahead:
                        score = max(score, iou(ahead, d.box))
                    if score < self.min_iou:
                        continue
                    guess = "" if t.after else "ahead" if last < self.min_iou else "still" if gone else ""
                    found.append((guess != "still", score, i, j, guess))
        pairs: dict[int, tuple[int, str]] = {}
        used_d: set[int] = set()
        for _, _, i, j, guess in sorted(found, reverse=True):
            if i not in pairs and j not in used_d:
                pairs[i] = j, guess
                used_d.add(j)
        for i, (j, guess) in pairs.items():  # somebody new is nearer to its last box: one of the two is this one
            t, last = self.tracks[i], iou(self.tracks[i].box, detections[j].box)
            if self.guess and not guess and not t.after and any(
                    k not in used_d and d.kind == t.kind and iou(t.box, d.box) > max(last, self.min_iou)
                    for k, d in enumerate(detections)):
                pairs[i] = j, "ahead"
        return [(i, j, guess) for i, (j, guess) in pairs.items()]

    def settle(self) -> list[Transition]:
        """End every guess as it looks now, as before the zones change or the camera is switched off."""
        return self._guarded(lambda: self._settle(None))

    def _settle(self, now: datetime | None) -> list[Transition]:
        """A guess becomes the track it was thought to be, or one of its own, as if that had been known at once. Then
        who stayed behind, if anybody, is the older one. `now`: the picture that `update` is at; None: do not wait."""
        out: list[Transition] = []
        for t in [t for t in self.tracks if t.after]:
            if now is None:
                same = t.still
            elif not t.still and seconds_since(now, t.first_seen) > GUESS_S:
                same = False  # too late, whatever it does now
            else:
                same = t.goes_on(now) if t.still or t.last_seen == now else None
            if same is None and now and seconds_since(now, t.last_seen) <= self.max_age_s:
                continue
            old, one, stayed = t.after, t if same else t.stayed, t.stayed
            if one:
                self.tracks.remove(one)
                out += self._replay(old, one.seen, now)
                for other in self.tracks:
                    if other.after is one:
                        other.after = old
            for x in (t, stayed):
                if x and x is not one:
                    (first, at), *rest = x.seen
                    vars(x).update(vars(_new(first, at, x.track_id)))
                    # It may be the same person after all. So with the feet cut off nobody is guessed into another zone
                    # than the older one's feet were seen in: a protected one may be among them.
                    x.seen_in = set(old.seen_in)
                    out += ([] if at == now else self._look(x, at)) + self._replay(x, rest, now)
        return out

    def _replay(self, t: Track, seen: list[tuple[Detection, datetime]], now: datetime | None) -> list[Transition]:
        out = []
        for d, at in seen:
            t.see(d, at)
            if at != now:  # `update` looks at this picture itself
                out += self._look(t, at)
        return out

    def _look(self, t: Track, now: datetime, expired: bool = False) -> list[Transition]:
        """What there is to report of a track in one picture. Of a guess nothing: it may be another track's."""
        out: list[Transition] = []
        if t.seen is not None:
            if t.last_seen == now:
                self._note(t)
            return out
        view = Detection(t.kind, t.box, t.score, t.category, t.color, t.clothing)
        if expired:
            zone = None
        else:  # only frames that actually show the object count towards a zone change
            zone = self._settled_zone(t, now) if t.last_seen == now else t.zone
        # `confirmed` stays: a clock set back can make a track look younger than it is, and its exit must not be lost
        if (t.confirmed or self._confirmed(t)) and zone != t.zone:
            if t.zone:
                left_at = t.last_seen if expired else now
                out.append(Transition("exited", t, t.zone, left_at,
                                      _dwell(t.entered, left_at), direction(t.origin, t.foot), view))
            if zone:
                t.entered = now
                out.append(Transition("entered", t, zone, now, None, direction(t.origin, t.foot), view))
            t.zone, t.guessed = zone, t.unsure and zone is not None
        t.confirmed = t.confirmed or self._confirmed(t)
        return out + [Transition(c.way, t, c.line, c.at, view=view) for c in self.lines.look(t, now, expired)]

    def update(self, detections: list[Detection], now: datetime) -> list[Transition]:
        """What there is to report of this picture."""
        # a box without height or width, as of somebody just below the picture, is no sighting
        found = [d for d in detections if d.box[2] > d.box[0] and d.box[3] > d.box[1]]
        return self._guarded(lambda: self._update(found, now), FAULTS, bool(found))

    def _guarded(self, work: Callable[[], list[Transition]], limit: float = float("inf"),
                 proof: bool = False) -> list[Transition]:
        """If `work` fails, whatever the cause, every track ends with it: one that cannot be handled must not stop the
        counting for good. The fault goes on to the sensor's health if it is the `limit`th in a row or a later one: by
        then no visit is open any more. `proof`: success shows that the tracker works, unlike a picture of nobody."""
        told = [(t, t.zone, t.entered, t.last_seen, t.foot,
                 Detection(t.kind, t.box, t.score, t.category, t.color, t.clothing))
                for t in self.tracks if t.zone]
        try:
            out = work()
            self.faults = 0 if proof else self.faults
            return out
        except Exception as exc:  # noqa: BLE001 - the class only
            self.faults += 1
            if self._logged is None or time.monotonic() - self._logged >= LOG_EVERY_S:
                self._logged = time.monotonic()
                log.warning("the tracker starts again after a fault: %s", type(exc).__name__)
            self.tracks, self._looked = [], None
            if self.faults >= limit:
                raise RuntimeError(Reason(f"the tracker fails again and again ({type(exc).__name__})")) from None
            return [Transition("exited", t, zone, at, _dwell(entered, at),
                               direction(t.origin, foot), view) for t, zone, entered, at, foot, view in told]

    def _update(self, detections: list[Detection], now: datetime) -> list[Transition]:
        if self._looked and seconds_since(now, self._looked) == float("inf"):  # the clock was set back: nobody can
            for t in self.tracks:  # say how long somebody who is in a zone now has been there
                t.entered = None if t.zone else t.entered
        before = [] if self.guess else self._settle(None)  # guesses of the time before it was switched off
        pairs = self._pairs(detections, now)
        after = {j: (self.tracks[i], guess == "still") for i, j, guess in pairs if guess}
        for i, j, guess in pairs:
            if not guess:
                self.tracks[i].see(detections[j], now)
        known = {j for _, j, guess in pairs if not guess}
        new = {}
        for j, d in enumerate(detections):
            if j not in known:
                new[j] = t = _new(d, now)
                if j in after:
                    t.after, t.still = after[j]
                    t.speed = None if t.still else t.after.speed
                    t.seen, t.seen_in = [(d, now)], set(t.after.seen_in)
                self.tracks.append(t)
        for t in self.tracks:
            if t.after and not t.still and not t.stayed:
                near_by = [(score, j) for j, x in new.items() if x.kind == t.kind and x.seen is None
                           and (score := iou(t.after.box, x.box)) >= self.min_iou]
                if near_by:
                    j = max(near_by)[1]
                    t.stayed, new[j].seen = new[j], [(detections[j], now)]
                    new[j].seen_in = set(t.after.seen_in)
        out = before + self._settle(now)
        self._looked = now
        waiting = {id(t.after) for t in self.tracks if t.after}

        keep: list[Track] = []
        for t in self.tracks:
            quiet = seconds_since(now, t.last_seen)
            if quiet == float("inf"):  # clock stepped back: restart this track's timers
                t.last_seen, quiet = now, 0.0
            expired = quiet > self.max_age_s and id(t) not in waiting and t.seen is None
            out += self._look(t, now, expired)
            if not expired:
                keep.append(t)
        self.tracks = keep
        return out
