"""Suggested zones from coarse counts (EXPERIMENTAL, W10). A heuristic, not a measurement.

Input: a grid of numbers the camera adapter keeps in memory (where tracks started, stopped and stood still;
adapters/vision/signalweave_adapter_vision/coverage.py). Output: a few rectangles in normalised coordinates, with
fixed text. Nothing is stored here and nothing in the input names a person, a vehicle or a time.

Steps: score each cell (starts + stops + standing seconds / DWELL_PER_VISIT), keep the cells holding at least
HOT_FRACTION of the busiest one (and MIN_CELL), join neighbours (8-way) into patches, keep patches with enough of
the total, take each patch's bounding rectangle, drop rectangles that are too big or that sit on an existing zone.
The limits below are guesses, checked against synthetic tracks only (tests/test_suggest.py), not on a real camera.
"""
from __future__ import annotations

import math

NOTE = ("Experimental, a suggestion, check it. A rough guess from where activity started, stopped or paused; "
        "not measured.")
COLS, ROWS = 16, 12
HOURS = 72  # the longest the adapter keeps counts, and never across a restart
DWELL_PER_VISIT = 10.0  # seconds of standing still that count as one start or stop
MIN_TOTAL = 20.0  # less activity than this in the whole grid: nothing is suggested
HOT_FRACTION = 0.25
MIN_CELL = 2.0
MIN_PATCH_SHARE = 0.10  # a patch needs this share of the whole grid's score
MAX_AREA = 0.5  # a rectangle over half the frame says nothing
MAX_SUGGESTIONS = 3
REASONS = {"edge": "Tracks often start or end here.", "stay": "Things often stay still here.",
           "both": "Tracks often start, end or pause here."}
LAYERS = ("starts", "stops", "dwell")


def valid_grid(grid) -> bool:
    """The grid is read from a file: only exactly the expected shape of finite, non-negative numbers is used."""
    if not isinstance(grid, dict) or grid.get("cols") != COLS or grid.get("rows") != ROWS:
        return False
    for k in LAYERS:
        v = grid.get(k)
        if not isinstance(v, list) or len(v) != COLS * ROWS:
            return False
        if not all(type(x) in (int, float) and math.isfinite(x) and 0 <= x <= 1e9 for x in v):
            return False
    return True


def _inside(poly, x: float, y: float) -> bool:
    inside = False
    for (x1, y1), (x2, y2) in zip(poly, poly[1:] + poly[:1], strict=True):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def suggest(grid: dict, existing: list[list[list[float]]] | None = None) -> list[dict]:
    """[{"polygon": [[x, y] * 4], "reason": text, "share": 0..1}], best first. `existing`: polygons of zones
    already defined; a rectangle whose centre is in one, or that holds the centre of one, is not suggested."""
    if not valid_grid(grid):
        return []
    n = COLS * ROWS
    score = [grid["starts"][i] + grid["stops"][i] + grid["dwell"][i] / DWELL_PER_VISIT for i in range(n)]
    total, top = sum(score), max(score)
    if total < MIN_TOTAL:
        return []
    hot = {i for i in range(n) if score[i] >= max(MIN_CELL, HOT_FRACTION * top)}
    out, seen = [], set()
    for first in sorted(hot):
        if first in seen:
            continue
        patch, todo = [], [first]
        seen.add(first)
        while todo:
            i = todo.pop()
            patch.append(i)
            x, y = i % COLS, i // COLS
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    j = (y + dy) * COLS + x + dx
                    if 0 <= x + dx < COLS and 0 <= y + dy < ROWS and j in hot and j not in seen:
                        seen.add(j)
                        todo.append(j)
        mass = sum(score[i] for i in patch)
        if mass < MIN_PATCH_SHARE * total:
            continue
        x0, x1 = min(i % COLS for i in patch) / COLS, (max(i % COLS for i in patch) + 1) / COLS
        y0, y1 = min(i // COLS for i in patch) / ROWS, (max(i // COLS for i in patch) + 1) / ROWS
        if (x1 - x0) * (y1 - y0) > MAX_AREA:
            continue
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        if any(_inside(p, cx, cy) or (x0 <= sum(q[0] for q in p) / len(p) <= x1
                                      and y0 <= sum(q[1] for q in p) / len(p) <= y1) for p in existing or []):
            continue
        edge = sum(grid["starts"][i] + grid["stops"][i] for i in patch)
        stay = sum(grid["dwell"][i] for i in patch) / DWELL_PER_VISIT
        both = edge and stay and min(edge, stay) >= 0.25 * max(edge, stay)
        kind = "both" if both else "edge" if edge >= stay else "stay"
        out.append({"polygon": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]], "reason": REASONS[kind],
                    "share": round(mass / total, 2)})
    out.sort(key=lambda s: (-s["share"], s["polygon"]))
    return [{**s, "polygon": [[round(a, 4), round(b, 4)] for a, b in s["polygon"]]} for s in out[:MAX_SUGGESTIONS]]
