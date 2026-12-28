"""Where tracks start, stop and linger, as coarse counts on a fixed grid (EXPERIMENTAL, W10).

Memory only while the camera runs; the one thing written out is a sidecar next to the preview frame (same
opt-in, same lifetime: removed when the camera closes, see camera.py). A cell holds a number, never a track,
a time of day, an id or a path. Counts go in hourly buckets and the buckets older than WINDOW_H are dropped, so
nothing older than three days is kept. A cell that a privacy mask or a masked zone touches counts nothing, and loses
what it holds when it gets to be one. While it is not known which zones are masked, nothing is counted.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime

from signalweave_sdk import seconds_since

from .zones import Zone, encloses

COLS, ROWS = 16, 12
BUCKET_S = 3600.0
WINDOW_H = 72
MAX_DWELL_STEP_S = 2.0  # one frame never counts for more than this, so a stalled camera adds no dwell
STILL = 0.02  # a foot that moved less than this (normalised) since the last frame is standing still
KINDS = ("person", "vehicle", "animal", "package")  # "motion" boxes say nothing about where things go


def cell_of(x: float, y: float) -> int:
    return min(ROWS - 1, max(0, int(y * ROWS))) * COLS + min(COLS - 1, max(0, int(x * COLS)))


def masked(masks: list[Zone], *points: tuple[float, float]) -> bool:
    return any(encloses(m, *p) for m in masks for p in points)


def _crosses(a, b, c, d) -> bool:
    def side(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    return side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0


def box_masked(masks: list[Zone], box) -> bool:
    """True if a mask touches the box: a point of the box (7x7 across it, corners and foot included) inside a
    mask, a mask corner inside the box, or an edge of the mask crossing an edge of the box (a thin mask through
    the middle). It errs towards leaving a box out."""
    x1, y1, x2, y2 = box
    pts = [(x1 + (x2 - x1) * i / 6, y1 + (y2 - y1) * j / 6) for i in range(7) for j in range(7)]
    corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    for m in masks:
        poly = list(m.polygon)
        if any(encloses(m, *p) for p in pts) or any(x1 <= px <= x2 and y1 <= py <= y2 for px, py in poly):
            return True
        if any(_crosses(a, b, c, d) for a, b in zip(poly, poly[1:] + poly[:1], strict=True)
               for c, d in zip(corners, corners[1:] + corners[:1], strict=True)):
            return True
    return False


class _Bucket:
    def __init__(self, start: datetime):
        self.start = start
        self.starts, self.stops, self.dwell = ([0.0] * (COLS * ROWS) for _ in range(3))


class Coverage:
    def __init__(self, masks: list[Zone] | None = None):
        self._hidden: tuple[Zone, ...] | None | bool = False  # False: never set
        self._blocked: frozenset[int] = frozenset()  # the cells that count nothing
        self._buckets: deque[_Bucket] = deque(maxlen=WINDOW_H + 1)
        self._last: dict[int, tuple[tuple[float, float], datetime]] = {}  # id(track) -> (foot, seen at)
        self.hide(masks or [])

    def hide(self, zones: list[Zone] | None) -> None:
        """The places that count nothing from now on: privacy masks and masked zones. None: not known which they
        are, so that every place may be one."""
        hidden = None if zones is None else tuple(zones)
        if hidden == self._hidden:
            return
        self._hidden = hidden
        self._blocked = frozenset(
            i for i in range(COLS * ROWS) if hidden is None or box_masked(
                hidden, (i % COLS / COLS, i // COLS / ROWS, (i % COLS + 1) / COLS, (i // COLS + 1) / ROWS)))
        for b in self._buckets:
            for layer in (b.starts, b.stops, b.dwell):
                for i in self._blocked:
                    layer[i] = 0.0

    def clear(self) -> None:
        self._buckets.clear()
        self._last.clear()

    def _bucket(self, now: datetime) -> _Bucket:
        """The bucket for `now`. One clock only (`now`, passed in): a backward step starts a new bucket, and
        buckets are dropped by their age, so no step can make the window longer than WINDOW_H hours."""
        self._expire(now)
        if not self._buckets or seconds_since(now, self._buckets[-1].start) >= BUCKET_S:
            self._buckets.append(_Bucket(now))
        return self._buckets[-1]

    def _expire(self, now: datetime) -> None:
        while self._buckets and WINDOW_H * 3600 < seconds_since(now, self._buckets[0].start) < float("inf"):
            self._buckets.popleft()

    def observe(self, tracks: list, finished: list, now: datetime, newly_confirmed: list) -> None:
        """`tracks`: those alive after this frame; `finished`: tracks that just ended; `newly_confirmed`:
        tracks that became confirmed on this frame. Only confirmed tracks of the KINDS count."""
        b = self._bucket(now)
        for t in newly_confirmed:
            if t.kind in KINDS and cell_of(*t.origin) not in self._blocked:
                b.starts[cell_of(*t.origin)] += 1
        for t in finished:
            self._last.pop(id(t), None)
            if t.kind in KINDS and t.confirmed and cell_of(*t.foot) not in self._blocked:
                b.stops[cell_of(*t.foot)] += 1
        live = set()
        for t in tracks:
            live.add(id(t))
            if t.kind not in KINDS or not t.confirmed or t.last_seen != now:
                continue
            prev = self._last.get(id(t))
            self._last[id(t)] = (t.foot, now)
            if prev is None or cell_of(*t.foot) in self._blocked:
                continue
            (px, py), seen = prev
            step = seconds_since(now, seen)
            if step == float("inf"):
                continue
            if max(abs(t.foot[0] - px), abs(t.foot[1] - py)) < STILL:
                b.dwell[cell_of(*t.foot)] += min(step, MAX_DWELL_STEP_S)
        for k in [k for k in self._last if k not in live]:
            del self._last[k]

    def snapshot(self, now: datetime) -> dict:
        """Numbers only: the three layers summed over the buckets still in the window."""
        self._expire(now)
        out = {"cols": COLS, "rows": ROWS, "hours": WINDOW_H,
               "starts": [0.0] * (COLS * ROWS), "stops": [0.0] * (COLS * ROWS), "dwell": [0.0] * (COLS * ROWS)}
        for b in self._buckets:
            for layer in ("starts", "stops", "dwell"):
                src, dst = getattr(b, layer), out[layer]
                for i, v in enumerate(src):
                    dst[i] += v
        for layer in ("starts", "stops", "dwell"):
            out[layer] = [round(v, 1) for v in out[layer]]
        return out
