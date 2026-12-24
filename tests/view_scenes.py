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


# -- a wider world, of which the camera sees a part: for what is blocked or moved ------------------------------------
WIDE, HIGH, MARGIN = 640, 360, 420  # the picture, and how much of the world lies around it


def world(seed):
    """Houses with windows, trees, a fence and a road, in soft colours, 3.3 pictures wide."""
    import cv2

    rng = np.random.default_rng(seed)
    w, h = WIDE + 2 * MARGIN, HIGH + 2 * MARGIN
    ground = MARGIN + int(HIGH * 0.45)
    out = np.empty((h, w, 3), np.uint8)
    out[:] = np.linspace(200, 170, h, dtype=np.uint8)[:, None, None]  # the sky
    out[ground:] = (95, 105, 100)
    x = 0
    while x < w:  # houses side by side, with a gap now and then
        wide, tall = (int(v) for v in rng.integers((90, 60), (240, 210)))
        colour = rng.integers(90, 215, 3)
        out[ground - tall:ground + 25, x:x + wide] = colour
        for wx in range(x + 12, x + wide - 24, int(rng.integers(30, 50))):
            for wy in range(ground - tall + 12, ground - 12, int(rng.integers(34, 50))):
                out[wy:wy + 20, wx:wx + 14] = rng.integers(20, 90, 3)
        x += wide + int(rng.integers(0, 70))
    for _ in range(30):  # bushes, kerbs, boxes
        cx, cy = int(rng.integers(0, w)), int(rng.integers(ground + 10, h))
        cv2.ellipse(out, (cx, cy), tuple(int(v) for v in rng.integers(8, 40, 2)), 0, 0, 360,
                    tuple(int(v) for v in rng.integers(30, 190, 3)), -1)
    road = ground + int(rng.integers(70, 110))
    out[road:road + 70] = 70
    for x in range(0, w, 60):
        out[road + 33:road + 37, x:x + 30] = 200
    leaves = rng.normal(0, 14, (h // 4 + 1, w // 4 + 1, 1))  # some texture, and little of it in the sky
    texture = cv2.resize(leaves, (w, h), interpolation=cv2.INTER_LINEAR)[..., None]
    texture[:ground] *= 0.2
    return np.clip(out + texture, 0, 255).astype(np.uint8)


def look(of, right=0.0, down=0.0, turn=0.0, zoom=1.0):
    """What a camera sees that was moved by these parts of the width of its picture."""
    import cv2

    middle = (of.shape[1] / 2 + right * WIDE, of.shape[0] / 2 + down * WIDE)
    m = cv2.getRotationMatrix2D(middle, turn, zoom)
    m[:, 2] += (WIDE / 2 - middle[0], HIGH / 2 - middle[1])
    return cv2.warpAffine(of, m, (WIDE, HIGH), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def with_cars(picture, seed, count=4):
    rng, out = np.random.default_rng(seed), picture.copy()
    for _ in range(count):
        x, y = int(rng.integers(0, WIDE - 130)), int(rng.integers(int(HIGH * 0.5), HIGH - 50))
        out[y:y + 45, x:x + 120] = rng.integers(20, 230, 3)
        out[y + 6:y + 20, x + 25:x + 95] = 40
        out[y + 38:y + 48, x + 12:x + 30] = out[y + 38:y + 48, x + 88:x + 106] = 15
    return out


def dimmed(picture, share):
    return (picture * share).astype(np.uint8)


def shaded(picture):
    """The left half in shade."""
    out = picture.copy()
    out[:, :WIDE // 2] = (out[:, :WIDE // 2] * 0.45).astype(np.uint8)
    return out


def infrared(picture):
    """Grey, bright in the middle and dark at the sides, with other brightness for each colour."""
    y, x = np.mgrid[-1:1:HIGH * 1j, -1:1:WIDE * 1j]
    grey = picture @ np.array([0.6, 0.1, 0.3]) * np.clip(1.0 - 0.6 * (x * x + y * y), 0.15, 1) * 0.6
    return np.repeat(grey[..., None], 3, axis=2).astype(np.uint8)


def headlights(picture, x=0.5):
    """Dark, but for two lamps and what they light."""
    import cv2

    light = np.zeros(picture.shape[:2], np.float32)
    for side in (-25, 25):
        cv2.circle(light, (int(x * WIDE) + side, int(HIGH * 0.6)), 14, 1.0, -1)
    glow = cv2.GaussianBlur(light, (0, 0), 45)
    return np.clip(picture * 0.03 + picture * (glow / glow.max())[..., None] * 0.8 + light[..., None] * 255, 0,
                   255).astype(np.uint8)


def falling(picture, seed, drops=250, snow=True):
    """Snow flakes or streaks of rain, at other places in each picture."""
    import cv2

    rng, out = np.random.default_rng(seed), picture.copy()
    for x, y in zip(rng.integers(0, WIDE, drops), rng.integers(0, HIGH, drops), strict=True):
        if snow:
            cv2.circle(out, (int(x), int(y)), int(rng.integers(1, 5)), (235, 235, 235), -1)
        else:
            cv2.line(out, (int(x), int(y)), (int(x) + 3, int(y) + 22), (190, 190, 190), 1)
    return out


def snowed(picture, ground=0.45):
    """The ground is white and the roofs are too: little is left of what was there."""
    out = picture.astype(float)
    top = int(HIGH * ground)
    out[top:] = out[top:] * 0.12 + 215
    out[:top] = out[:top] * 0.6 + 80
    return np.clip(out, 0, 255).astype(np.uint8)


def person(picture, x=0.3, wide=0.45):
    """Somebody who stands close to the camera."""
    out = picture.copy()
    a, b = int(x * WIDE), int((x + wide) * WIDE)
    out[int(HIGH * 0.1):, a:b] = (70, 60, 90)
    out[int(HIGH * 0.1):int(HIGH * 0.45), a + (b - a) // 4:b - (b - a) // 4] = (120, 140, 180)
    return out


def fogged(picture, share):
    return (picture * (1 - share) + 190 * share).astype(np.uint8)


def blurred(picture, sigma):
    import cv2

    return cv2.GaussianBlur(picture, (0, 0), sigma)


def covered(value=60):
    """A thing right in front of the lens: a soft slope of one colour."""
    return np.repeat(np.linspace(value * 0.8, value * 1.2, WIDE)[None, :, None], HIGH, axis=0).repeat(3, axis=2).astype(
        np.uint8)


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
