"""Property zones and privacy masks as polygons in normalised image coordinates (0..1)."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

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


def _crosses_itself(pts: tuple[tuple[float, float], ...]) -> bool:
    """Whether two sides that are not neighbours touch or cross."""
    def turn(a, b, c) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    def meet(a, b, c, d) -> bool:
        return (turn(a, b, c) * turn(a, b, d) <= 0 and turn(c, d, a) * turn(c, d, b) <= 0
                and all(max(min(a[i], b[i]), min(c[i], d[i])) <= min(max(a[i], b[i]), max(c[i], d[i])) for i in (0, 1)))

    sides = list(zip(pts, pts[1:] + pts[:1], strict=True))
    return any(meet(*sides[i], *sides[j]) for i in range(len(sides)) for j in range(i + 2, len(sides))
               if (i, j) != (0, len(sides) - 1))


@lru_cache(maxsize=8)
def _to_keep(masks: tuple[Zone, ...], height: int, width: int):
    """255 where a pixel may be seen, 0 in every mask. Each mask is drawn by itself: OpenCV leaves out what is enclosed
    twice, where masks overlap or the line of one crosses itself. Such a line is filled up to its outer edge."""
    import cv2
    import numpy as np

    keep = np.full((height, width), 255, np.uint8)
    for m in masks:
        one = np.zeros_like(keep)
        cv2.fillPoly(one, [np.array([(round(x * (width - 1)), round(y * (height - 1))) for x, y in m.polygon],
                                    np.int32)], 255)
        if _crosses_itself(m.polygon):
            outer, _ = cv2.findContours(one, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
            cv2.drawContours(one, outer, -1, 255, cv2.FILLED)
        keep[one > 0] = 0
    return keep


def apply_masks(frame, masks: list[Zone]):
    """Return a copy of the frame with mask polygons blacked out. Runs before detection and
    preview, so nothing downstream ever sees those pixels."""
    if not masks:
        return frame
    import cv2

    return cv2.bitwise_and(frame, frame, mask=_to_keep(tuple(masks), *frame.shape[:2]))
