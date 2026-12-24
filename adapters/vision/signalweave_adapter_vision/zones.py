"""Property zones and privacy masks as polygons in normalised image coordinates (0..1)."""
from __future__ import annotations

from dataclasses import dataclass

from signalweave_events.privacy import IDENTIFIER_RE, ZONE


@dataclass(frozen=True)
class Zone:
    name: str
    polygon: tuple[tuple[float, float], ...]

    def contains(self, x: float, y: float) -> bool:
        inside, pts = False, self.polygon
        for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1], strict=True):
            if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                inside = not inside
        return inside


def encloses(zone: Zone, x: float, y: float) -> bool:
    """For masks: inside by the rule that they are drawn with (`_enclosed`), also where the line goes around twice."""
    turns, pts = 0, zone.polygon
    for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1], strict=True):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            turns += 1 if y2 > y1 else -1
    return turns != 0


def _segment_distance(x, y, a, b) -> float:
    (x1, y1), (x2, y2) = a, b
    dx, dy = x2 - x1, y2 - y1
    t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy)))
    return ((x - x1 - t * dx) ** 2 + (y - y1 - t * dy) ** 2) ** 0.5


def near(zone: Zone, x: float, y: float, margin: float) -> bool:
    """Inside the zone, or within `margin` of its edge."""
    pts = zone.polygon
    return zone.contains(x, y) or any(
        _segment_distance(x, y, a, b) <= margin for a, b in zip(pts, pts[1:] + pts[:1], strict=True))


def reaches(zone: Zone, x: float, top: float, bottom: float) -> bool:
    """Whether the zone has any part of the upright line at `x` from `top` to `bottom`."""
    pts = zone.polygon
    return zone.contains(x, top) or zone.contains(x, bottom) or any(
        (x1 > x) != (x2 > x) and top <= (y2 - y1) * (x - x1) / (x2 - x1) + y1 <= bottom
        for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1], strict=True))


def touches(zone: Zone, box, margin: float) -> bool:
    """Whether any part of the zone is in the box or within `margin` beside it."""
    left, top, right, bottom = box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin
    if zone.contains((left + right) / 2, (top + bottom) / 2):
        return True  # also a box that is wholly inside the zone, where no line meets it
    pts = zone.polygon
    for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1], strict=True):
        first, last = 0.0, 1.0  # the part of the line that is in the box
        for start, step, low, high in ((x1, x2 - x1, left, right), (y1, y2 - y1, top, bottom)):
            if step == 0:
                if not low <= start <= high:
                    break
                continue
            a, b = sorted(((low - start) / step, (high - start) / step))
            first, last = max(first, a), min(last, b)
            if first > last:
                break
        else:
            return True
    return False


def parse_zones(specs: list[dict]) -> list[Zone]:
    zones = []
    for s in specs:
        pts = tuple((float(x), float(y)) for x, y in s["polygon"])
        if len(pts) < 3 or not all(0 <= v <= 1 for p in pts for v in p):
            raise ValueError(f"zone {s.get('name')!r}: need 3+ points with coordinates in 0..1")
        name = str(s["name"])
        if not ZONE.fullmatch(name) or IDENTIFIER_RE.search(name):
            raise ValueError(f"zone name {name!r}: letters, digits, space, _ and - only, starting with a letter")
        zones.append(Zone(name, pts))
    return zones


def _enclosed(pts, height: int, width: int):
    """The pixels that the closed line goes around, however often (the nonzero winding rule). OpenCV instead leaves out
    what is enclosed twice, such as the middle of a line that crosses itself."""
    import numpy as np

    turns = np.zeros((height, width + 1), np.int16)  # small: a node has little memory, and a frame may be 4K
    for (x1, y1), (x2, y2) in zip(pts, [*pts[1:], pts[0]], strict=True):
        if y1 != y2:
            rows = np.arange(min(y1, y2), max(y1, y2))
            at = np.ceil(x1 + (rows - y1) * (x2 - x1) / (y2 - y1)).astype(int)
            turns[rows, at] += 1 if y2 > y1 else -1  # each row comes once
    np.cumsum(turns, axis=1, dtype=np.int16, out=turns)
    return turns[:, :width] != 0


def _to_keep(masks: list[Zone], height: int, width: int):
    """255 where a pixel may be seen, 0 in every mask. Each is drawn by itself: in one call, OpenCV leaves out where two
    of them overlap."""
    import cv2
    import numpy as np

    keep = np.full((height, width), 255, np.uint8)
    for m in masks:
        pts = [(round(x * (width - 1)), round(y * (height - 1))) for x, y in m.polygon]
        cv2.fillPoly(keep, [np.array(pts, np.int32)], 0)  # with the line itself
        keep[_enclosed(pts, height, width)] = 0
    return keep


class Blackout:
    """Blacks out the masks of one camera. Runs before detection and preview, so nothing downstream ever sees those
    pixels. What is to be hidden is drawn again only when the masks or the size of the frames change, and is gone with
    the camera."""

    def __init__(self) -> None:
        self._drawn: tuple[object, object] = None, None

    def keep(self, size: tuple[int, int], masks: list[Zone]):
        """255 where a frame of this size (height, width) may be seen, 0 in every mask."""
        wanted, drawn = (size, tuple(masks)), self._drawn
        if drawn[0] != wanted:
            drawn = self._drawn = wanted, _to_keep(list(wanted[1]), *size)
        return drawn[1]

    def __call__(self, frame, masks: list[Zone]):
        """A copy of the frame with the masks black, or the frame itself if there are none."""
        if not masks:
            return frame
        import cv2

        return cv2.bitwise_and(frame, frame, mask=self.keep(frame.shape[:2], masks))


def apply_masks(frame, masks: list[Zone]):
    """`Blackout` for a single frame."""
    return Blackout()(frame, masks)
