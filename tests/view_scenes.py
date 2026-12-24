"""Made-up pictures for the tests of the camera's view: rectangles and lines from a fixed seed, and a sensor's noise."""
import threading
import time

import numpy as np


def scene(seed=1, width=320, height=180):
    """A street of sorts: a bright sky, a dark ground, and things on it."""
    rng = np.random.default_rng(seed)
    picture = np.full((height, width, 3), 150, np.uint8)
    picture[height // 2:] = 90
    for _ in range(25):
        x, y = rng.integers(0, width - 20), rng.integers(0, height - 20)
        w, h = rng.integers(8, 60, 2)
        picture[y:y + h, x:x + w] = rng.integers(40, 220, 3)
    picture[::30] = 60
    return picture


def noisy(picture, rng, sigma=1.5):
    return np.clip(picture + rng.normal(0, sigma, picture.shape), 0, 255).astype(np.uint8)


class Show:
    """What a made-up camera sees. `stick` makes it repeat one picture, `live` ends that."""

    def __init__(self, picture=None):
        self.picture, self._rng = scene() if picture is None else picture, np.random.default_rng(7)
        self.stuck, self.captures = None, []

    def stick(self, *pictures):
        self.stuck = list(pictures) or [self.picture]

    def live(self):
        self.stuck = None

    def __call__(self, source):  # in place of camera._capture
        self.captures.append(Capture(self))
        return self.captures[-1]


class Capture:
    def __init__(self, show):
        self.show, self.count, self.unplugged, self.released = show, 0, False, threading.Event()

    def isOpened(self):  # noqa: N802 - OpenCV's name
        return True

    def read(self):
        time.sleep(0.002)
        self.count += 1
        stuck = self.show.stuck
        frame = stuck[self.count % len(stuck)].copy() if stuck else noisy(self.show.picture, self.show._rng)
        return not self.unplugged, frame

    def release(self):
        self.released.set()
