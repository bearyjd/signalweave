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


def apply_masks(frame, masks: list[Zone]):
    """Return a copy of the frame with mask polygons blacked out. Runs before detection and
    preview, so nothing downstream ever sees those pixels."""
    if not masks:
        return frame
    import cv2
    import numpy as np

    h, w = frame.shape[:2]
    out = frame.copy()
    for m in masks:  # one at a time: OpenCV leaves open what two polygons of one call have in common
        cv2.fillPoly(out, [np.array([(round(x * (w - 1)), round(y * (h - 1))) for x, y in m.polygon], np.int32)],
                     (0, 0, 0))
    return out
