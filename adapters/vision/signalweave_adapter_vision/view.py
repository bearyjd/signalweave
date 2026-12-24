"""Is the picture of a camera stuck? (EXPERIMENTAL, ADR-0032; `view_checks = ["frozen"]`, off by default)

A live camera is taken to give no picture twice while there is light, because its sensor is never free of noise. So the
same few pictures again and again mean that the camera, its driver or the stream repeats itself. That a real camera
never repeats a picture was not measured.

Only checksums are kept, in memory, and none of them leaves the object: no picture, and nothing on disk.
"""
from __future__ import annotations

import zlib
from collections import deque

from .zones import Blackout, Zone

CHECKS = ("frozen",)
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
