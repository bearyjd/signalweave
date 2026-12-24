"""Is the picture of a camera stuck, blocked, or of another place than before? (EXPERIMENTAL, off by default:
`view_checks` in the camera's settings)

`Frozen` (ADR-0032): a live camera is taken to give no picture twice while there is light, because its sensor is never
free of noise. So the same few pictures again and again mean that the camera, its driver or the stream repeats itself.
That a real camera never repeats a picture was not measured.

Only checksums are kept, in memory, and none of them leaves the object: no picture, and nothing on disk.

`View` (ADR-0035): compares the picture with how it looked in the first ten minutes. For that it keeps a coarse outline
of the scene, 160x90 numbers that say how strong the edges are in each cell, averaged over minutes. That is no picture,
but it shows where a house or a fence stands, so it stays in the memory of this process: it is in no event, log, error
or file, and is gone with the object. What leaves is one word of a closed list, and since when.
"""
from __future__ import annotations

import threading
import zlib
from collections import deque
from typing import NamedTuple

from .zones import Blackout, Zone

CHECKS = ("frozen", "blocked", "moved")
PERIOD_S = 1.0  # one picture is looked at in this time, whatever `max_fps` is
REPEATS = 60  # this many in a row without a new one: frozen
REPEATS_STREAM = 300  # for rtsp://: an encoder may repeat pictures of a still scene (not measured)
NEW = 5  # this many new ones in a row: no longer frozen
HELD = 64  # so a loop of up to this many pictures is found too
GRID = (160, 90)  # cells, for `_shows_something`
LIGHT = (24, 245)  # a cell between these is neither dark nor overexposed
MIN_LIT = 0.05  # the share of the visible cells that must be so
MIN_DETAIL = 6.0  # mean strength of the edges (Sobel, 3x3) in them: a flat picture has less


class Frozen:
    """Counts pictures, not time, so that neither a step of the clock nor a camera that is opened again matters."""

    def __init__(self, repeats: int = REPEATS):
        self.stuck = False
        self._needed, self._repeats, self._new = repeats, 0, 0
        self._held: deque[int] = deque(maxlen=HELD)
        self._blackout = Blackout()

    def sample(self, picture, hidden: list[Zone]) -> None:
        """`picture` has its masks black already. `hidden`: the masks and the protected zones, so that nothing that
        happens in those can end a fault and tell of itself."""
        picture = self._blackout(picture, hidden)
        number = zlib.crc32(picture)
        if number not in self._held:
            self._held.append(number)
            self._repeats, self._new = 0, self._new + 1
            if self._new >= NEW:
                self.stuck = False
            return
        self._new = 0
        if self._shows_something(picture, hidden):
            self._repeats += 1
            if self._repeats >= self._needed:
                self.stuck = True

    def _shows_something(self, picture, hidden: list[Zone]) -> bool:
        """A black or overexposed picture is the same each time also from a good camera, so it proves nothing."""
        import cv2
        import numpy as np

        visible = cv2.resize(self._blackout.keep(picture.shape[:2], hidden), GRID, interpolation=cv2.INTER_AREA) == 255
        visible = cv2.erode(visible.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0  # not the edges of the masks
        if not visible.any():
            return False
        grey = cv2.cvtColor(cv2.resize(picture, GRID, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        lit = (grey[visible] >= LIGHT[0]) & (grey[visible] <= LIGHT[1])
        edges = cv2.magnitude(cv2.Sobel(grey, cv2.CV_32F, 1, 0), cv2.Sobel(grey, cv2.CV_32F, 0, 1))
        return bool(lit.mean() >= MIN_LIT and edges[visible].mean() >= MIN_DETAIL)


# -- blocked, too dark, moved ---------------------------------------------------------------------------------------
# All of these are first values from made-up pictures. A look is one picture, one a second.
MIN_VISIBLE = 0.35  # with less of the picture left by the masks, nothing is judged
BLACK = 12.0  # mean brightness (0 to 255) below which it is too dark
TILES = (16, 9)
TILE_DETAIL = 5.0  # mean strength of the edges in a tile that can be missed later
MIN_TILES = 10  # this many of them, or the scene is too flat to judge
LOST = 0.25  # a tile below this part of what it had, for the light there is, has lost its detail
BLOCKED, CLEAR = 0.6, 0.4  # the share of lost tiles from which it is blocked, and under which it no longer is
LOOKS_ON, LOOKS_OFF = 600, 120  # for so many looks, before a dark or blocked picture is told, and before its end is
MINUTE = 60  # looks that make one outline: people, cars and branches fade in it
LEARN = 10  # outlines that make a reference
FAR = (40, 22)  # cells, sideways and up or down: how far a shift is looked for
SHIFTED = 3  # cells from which a shift counts (2% of the width)
ALIKE, SURE, WORSE = 0.4, 0.45, 0.2  # how well two outlines match, from -1 to 1
MOVED_ON, BACK_ON = 10, 3  # outlines in a row
UNLIKE, UNLIKE_ANY_LIGHT = 60, 1440  # outlines that match nowhere: in the light of the reference, and in any
SAME_LIGHT = 1.5
FAULTS = ("dark", "blocked", "moved", "other_view")
MIX_EVERY, MIX = 60, 0.1  # how the reference follows the seasons


class _Lasting:
    """Whether something is so: it must have been for `on` looks, and must not have been for `off` in a row to end. A
    look at which it was not takes back `back` of those at which it was."""

    def __init__(self, on: int, off: int, back: int):
        self.so, self.since, self.ended = False, 0.0, 0.0
        self._on, self._off, self._back, self._yes, self._no = on, off, back, 0, 0

    def step(self, so: bool, now: float) -> None:
        if so:
            if not self._yes:
                self.since = now
            self._yes, self._no = min(self._yes + 1, self._on), 0
            self.so = self.so or self._yes == self._on
            return
        if not self._no:
            self.ended = now
        self._no += 1
        if not self.so:
            self._yes = max(0, self._yes - self._back)
        elif self._no >= self._off:
            self.so, self._yes = False, 0

    def interrupted(self) -> None:
        """Nobody can tell for a while. What had begun must begin again; what is so stays so."""
        if not self.so:
            self._yes = 0


def match(a, a_there, b, b_there):
    """How well `b` matches `a` when it is moved by each of the shifts up to `FAR`, from -1 to 1:
    the correlation of the two over the cells that are visible in both. The middle of the answer is no shift."""
    import numpy as np

    size = (a.shape[0] + FAR[1] + 8, a.shape[1] + FAR[0] + 16)  # so that nothing wraps around: 120 by 216
    a, b, a_there, b_there = a * a_there, b * b_there, a_there.astype(float), b_there.astype(float)
    fa, faa, fm, fb, fbb, fn = np.fft.rfft2(np.stack([a, a * a, a_there, b, b * b, b_there]), size)
    both, sa, saa, sb, sbb, sab = np.fft.irfft2(
        np.stack([fm.conj() * fn, fa.conj() * fn, faa.conj() * fn, fm.conj() * fb, fm.conj() * fbb, fa.conj() * fb]),
        size)
    n = np.maximum(both, 1.0)
    spread = np.sqrt(np.maximum(saa - sa * sa / n, 0) * np.maximum(sbb - sb * sb / n, 0))
    out = np.where((both > 0.3 * a_there.sum()) & (spread > 1e-6), (sab - sa * sb / n) / np.maximum(spread, 1e-6), -1.0)
    rows, columns = np.arange(-FAR[1], FAR[1] + 1), np.arange(-FAR[0], FAR[0] + 1)
    return out[np.ix_(rows, columns)]


class _Fit(NamedTuple):
    here: float  # how well it matches within one cell of where it is
    best: float  # and at best
    shift: tuple[int, int]  # there: cells to the right and down

    @property
    def elsewhere(self) -> bool:
        return self.best >= SURE and self.best - self.here >= WORSE and max(map(abs, self.shift)) >= SHIFTED

    @property
    def same(self) -> bool:
        return self.here >= ALIKE and not self.elsewhere


class _Seen:
    """What some looks have in common: the outline, and the light."""

    def __init__(self, edges, light: float):
        self.edges, self.light = edges, light

    def mixed(self, other: _Seen, share: float) -> _Seen:
        return _Seen(self.edges * (1 - share) + other.edges * share, self.light * (1 - share) + other.light * share)


class View:
    """`said` is the answer: (view, since when by the clock of `sample`, how a new reference came to be). It is replaced
    and never changed, so another thread may read it. `accept` may be called from another thread too."""

    def __init__(self, checks, learned: str = "start"):
        self.checks, self._blackout = frozenset(checks), Blackout()
        self._drawn = None  # what `_there` and `_tiled` were made from
        self._there = self._tiled = None
        self._accept, self._telling = False, threading.Lock()
        self._dark = _Lasting(LOOKS_ON, LOOKS_OFF, 4)
        self._blocked = _Lasting(LOOKS_ON, LOOKS_OFF, 4)
        self._blind = _Lasting(LOOKS_ON, LOOKS_OFF, 4)  # nothing to compare, and no check that would call it blocked
        self._begin(learned)
        self.said: tuple[str, float, str | None] | None = None  # None before the first look

    def _begin(self, learned: str) -> None:
        """Learn the view anew."""
        self._learned = learned
        self._reference: _Seen | None = None
        self._sum, self._light, self._looks = 0.0, 0.0, 0
        self._minutes: list[_Seen] = []
        self._flat = _Lasting(MINUTE, 1, MINUTE)
        self._moved = _Lasting(MOVED_ON, BACK_ON, MOVED_ON)
        self._other = _Lasting(UNLIKE, BACK_ON, UNLIKE)
        self._shift, self._unlike, self._unlike_since, self._matched = (0, 0), 0, 0.0, 0

    def accept(self) -> None:
        """A person says that the view is right as it is. Not while nothing of it is left to see: then there is
        nothing to learn, and what is said of it stays true."""
        self._accept = True

    def sample(self, picture, hidden: list[Zone], now: float) -> None:
        """One look. `picture` and `hidden` as for `Frozen.sample`: no pixel in a hidden place, nor the edge of one, has
        a part in anything that is said here."""
        if self._accept:
            self._accept = False
            if not (self._blocked.so or self._blind.so):
                self._begin("person")
        view = self._look(picture, hidden, now)
        if self.said is None or self.said[0] != view:
            faults = {"dark": self._dark, "blocked": self._blocked, "moved": self._moved, "other_view": self._other}
            since, before = now, self.said and self.said[0]
            if self._blind.so or before == "not_checked" and self._blind.ended > self.said[1]:
                faults["not_checked"] = self._blind  # and not for want of a visible part or of detail
            if view in faults:
                since = faults[view].since
                if before in faults and not faults[before].so:  # it was hidden behind the other one until that ended
                    since = max(since, faults[before].ended)
                self._learned = None if self._reference else self._learned
            elif view == "ok" and before in faults:
                since = faults[before].ended
            self.said = view, min(since, now), None
        with self._telling:
            self.said = *self.said[:2], self._learned if view == "ok" else None

    def told(self) -> None:
        """The new reference was reported."""
        with self._telling:
            self._learned, self.said = None, (*self.said[:2], None)

    def _look(self, picture, hidden: list[Zone], now: float) -> str:
        self._draw(picture.shape[:2], hidden)
        if self._there.mean() < MIN_VISIBLE:
            return "not_checked"
        seen = self._see(picture, hidden)
        was = self._dark.so
        self._dark.step(seen.light < BLACK, now)
        if self._dark.so and not was:
            self._interrupted(self._blocked, self._blind)
        if seen.light >= BLACK:
            self._compare(seen.edges, seen.light, now)
        if self._dark.so:
            return "dark"
        if self._blocked.so:
            return "blocked"
        if self._moved.so:
            return "moved"
        if self._other.so:
            return "other_view"
        if self._blind.so:
            return "not_checked"
        return "ok" if self._reference else "not_checked" if self._flat.so else "learning"

    def _interrupted(self, *more: _Lasting) -> None:
        """It is dark or blocked from now on, so that nothing is compared."""
        for x in (self._moved, self._other, *more):
            x.interrupted()
        self._sum, self._light, self._looks = 0.0, 0.0, 0

    def _see(self, picture, hidden: list[Zone]) -> _Seen:
        import cv2
        import numpy as np

        small = cv2.resize(self._blackout(picture, hidden), GRID, interpolation=cv2.INTER_AREA)
        grey = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32), (3, 3), 0)
        edges = cv2.magnitude(cv2.Sobel(grey, cv2.CV_32F, 1, 0), cv2.Sobel(grey, cv2.CV_32F, 0, 1)) * self._there
        return _Seen(edges, float(grey[self._there].mean()))

    def _draw(self, size: tuple[int, int], hidden: list[Zone]) -> None:
        """Which cells may be used: those that are visible as a whole, but for two beside each hidden place, because the
        strength of an edge is taken from the cells around."""
        import cv2
        import numpy as np

        keep = self._blackout.keep(size, hidden)
        if keep is self._drawn:
            return
        whole = (cv2.resize(keep, GRID, interpolation=cv2.INTER_AREA) == 255).astype(np.uint8)
        there = cv2.erode(whole, np.ones((5, 5), np.uint8)) > 0
        self._drawn, self._there, self._tiled = keep, there, self._per_tile(there)

    @staticmethod
    def _per_tile(cells):
        wide, high = GRID[0] // TILES[0], GRID[1] // TILES[1]
        return cells.reshape(TILES[1], high, TILES[0], wide).sum(axis=(1, 3))

    def _detail(self, edges):
        """The mean strength in each tile of which at least half may be used, the strongest first."""
        import numpy as np

        used = self._tiled >= GRID[0] * GRID[1] / (TILES[0] * TILES[1]) / 2
        return np.sort(self._per_tile(edges)[used] / self._tiled[used])[::-1]

    def _lost(self, edges, light: float) -> float:
        """The share of the tiles with detail that lost it. Less light makes every edge weaker, so that much is allowed.
        The strongest tiles are compared with the strongest, wherever they are, so that a camera which looks at
        something else with as much detail is not called blocked. One that was turned to the sky or a wall is."""
        had = self._detail(self._reference.edges)
        had = had[had >= TILE_DETAIL]
        has = self._detail(edges)[:len(had)]
        least = LOST * had[:len(has)] * min(1.0, light / self._reference.light)
        return float((has < least).mean()) if len(has) else 0.0

    def _compare(self, edges, light: float, now: float) -> None:
        if self._reference is None:
            flat = int((self._detail(edges) >= TILE_DETAIL).sum()) < MIN_TILES
            self._flat.step(flat, now)
            if flat:
                return
        else:
            lost = self._lost(edges, light)
            gone = self._blocked if "blocked" in self.checks else self._blind
            was = gone.so
            gone.step(lost >= (CLEAR if was else BLOCKED), now)
            if gone.so and not was:
                self._interrupted()
            if lost >= BLOCKED:
                return  # nothing to compare
        self._sum, self._light, self._looks = self._sum + edges, self._light + light, self._looks + 1
        if self._looks < MINUTE:
            return
        seen = _Seen(self._sum / self._looks, self._light / self._looks)
        self._sum, self._light, self._looks = 0.0, 0.0, 0
        if self._reference is None:
            self._learn(seen)
        else:
            self._judge(seen, now)

    def _learn(self, seen: _Seen) -> None:
        """Ten minutes in a row that match each other: a camera that is still being turned into place is not learned."""
        if self._minutes and not self._fit(self._minutes[-1], seen).same:
            self._minutes = []
        self._minutes.append(seen)
        if len(self._minutes) == LEARN:
            self._reference = _Seen(sum(m.edges for m in self._minutes) / LEARN,
                                    sum(m.light for m in self._minutes) / LEARN)
            self._minutes = []

    def _outline(self, seen: _Seen):
        """The strength of the edges relative to that around them, so that light and shade cancel out."""
        import cv2
        import numpy as np

        there = self._there.astype(np.float32)
        around = cv2.blur(seen.edges.astype(np.float32) * there, (15, 15)) / np.maximum(cv2.blur(there, (15, 15)), 1e-6)
        return seen.edges / (around + 0.3 * max(float(seen.edges[self._there].mean()), 1e-6))

    def _fit(self, reference: _Seen, seen: _Seen) -> _Fit:
        import numpy as np

        found = match(self._outline(reference), self._there, self._outline(seen), self._there)
        y, x = FAR[1], FAR[0]
        dy, dx = np.unravel_index(int(found.argmax()), found.shape)
        return _Fit(float(found[y - 1:y + 2, x - 1:x + 2].max()), float(found.max()), (int(dx) - x, int(dy) - y))

    def _judge(self, seen: _Seen, now: float) -> None:
        fit = self._fit(self._reference, seen) if "moved" in self.checks else _Fit(1.0, 1.0, (0, 0))
        if fit.same:
            self._unlike = 0
            self._moved.step(False, now)
            self._other.step(False, now)
            self._matched += 1
            if self._matched >= MIX_EVERY and fit.shift == (0, 0):
                self._matched, self._reference = 0, self._reference.mixed(seen, MIX)
            return
        if not self._unlike:
            self._unlike_since = now
        self._unlike += 1
        if fit.elsewhere:
            if not self._moved.so and max(abs(a - b) for a, b in zip(fit.shift, self._shift, strict=True)) > 1:
                self._moved.step(False, now)  # a shift that changes is not a camera that was moved once
                self._shift = fit.shift
            self._moved.step(True, now)
        elif not self._moved.so:
            self._moved.step(False, now)
        if max(seen.light, self._reference.light) <= SAME_LIGHT * min(seen.light, self._reference.light):
            self._other.step(True, now)
        if self._unlike >= UNLIKE_ANY_LIGHT and not self._other.so:
            self._other.so, self._other.since = True, self._unlike_since
