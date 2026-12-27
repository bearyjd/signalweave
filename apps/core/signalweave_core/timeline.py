"""One period in equal cells: whether the box moved, how loud each radio band was, what each camera zone counted and
which registered devices were there (ADR-0049). Operators only. A cell that nothing was known of says so; it is never
shown as quiet, stopped or away. Nothing here joins one row to another: a person does that."""
from __future__ import annotations

from datetime import datetime, timedelta

from signalweave_events import format_ts, parse_ts

from .coverage import COUNTED, Scope, coverage
from .service import CoreService

CELLS = 96
VISITS = tuple(f"vision.{kind}.entered" for kind in ("vehicle", "person", "animal", "package")) + (
    "vision.person.detected",)


def timeline(core: CoreService, now: datetime, hours: int) -> dict:
    step = timedelta(hours=hours) / CELLS
    start = now - step * CELLS
    since = format_ts(start)
    gone = core.forgotten_nodes()

    def cell(stamp: str) -> int | None:
        at = parse_ts(stamp)
        return min(CELLS - 1, int((at - start) / step)) if start <= at <= now else None

    def read(kind: str, begin: str | None = since):
        for e in core.events(kind, since=begin):
            if e["node_id"] not in gone:
                yield e

    moving: dict[str, list] = {}  # node -> cells: None not known, True moved, False stood
    simulated: set = set()
    bands: dict[tuple, list] = {}
    counts: dict[tuple, list] = {}
    with core.snapshot():
        for kind in ("gps.fix", "rf.band_power"):
            for e in read(kind):
                i, m = cell(e["timestamp"]), e["metadata"]
                if i is None:
                    continue
                if kind == "rf.band_power":
                    key = (e["node_id"], m["band"])
                    row = bands.setdefault(key, [None] * CELLS)
                    row[i] = m["power_dbm"] if row[i] is None else max(row[i], m["power_dbm"])
                    if e["provenance"].get("synthetic"):
                        simulated.add(("band", *key))
                if "moving" in m:
                    row = moving.setdefault(e["node_id"], [None] * CELLS)
                    row[i] = bool(row[i]) or m["moving"]  # any movement in a cell makes it a moving one
                    if e["provenance"].get("synthetic"):
                        simulated.add(("moving", e["node_id"]))
        for kind in VISITS:
            for e in read(kind):
                i = cell(e["timestamp"])
                if i is None:
                    continue
                key = (e["node_id"], e["sensor_id"], e.get("zone") or "")
                counts.setdefault(key, [0] * CELLS)[i] += 1
                if e["provenance"].get("synthetic"):
                    simulated.add(("camera", key[0], key[1]))
        seen = coverage(core, start, now, now, Scope(COUNTED))
        presence: dict[tuple, list] = {}
        for e in read("presence.enrolled_device", None):  # all that is kept: the state at the start is from before
            m = e["metadata"]
            presence.setdefault((e["node_id"], m["enrollment_ref"]), []).append(
                (e["timestamp"], None if m.get("withdrawn") else m["present"]))

    watched = {}
    for key, stretches in seen.sensors.items():
        if key[0] in gone:
            continue
        cells = [None] * CELLS  # None: not expected then, such as before the camera was installed
        for s in stretches:
            first, last = cell(format_ts(max(s.start, start))), cell(format_ts(min(s.end, now)))
            if first is None or last is None:
                continue
            for i in range(first, last + 1):
                a, b = start + step * i, start + step * (i + 1)
                if s.start < b and s.end > a and cells[i] != "not_watched":
                    # the worst of what lies in the cell
                    cells[i] = s.state if cells[i] in (None, "watched") or s.state == "not_watched" else cells[i]
        watched[key] = cells

    cameras = []
    for node, sensor in sorted({*watched, *((n, s) for n, s, _ in counts)}):
        zones = [{"zone": z, "counts": row} for (n, s, z), row in sorted(counts.items()) if (n, s) == (node, sensor)]
        cameras.append({"node_id": node, "sensor_id": sensor, "watched": watched.get((node, sensor), [None] * CELLS),
                        "zones": zones, "simulated": ("camera", node, sensor) in simulated})

    devices = []
    for (node, ref), said in sorted(presence.items()):
        said.sort()
        if said[-1][1] is None:  # withdrawn: nothing of it is shown
            continue
        cells, state, i = [], None, 0
        for n in range(CELLS):
            end = format_ts(start + step * (n + 1))
            while i < len(said) and parse_ts(said[i][0]) <= parse_ts(end):
                state, i = said[i][1], i + 1
            cells.append(state)
        devices.append({"node_id": node, "ref": ref, "present": cells})

    return {"start": since, "end": format_ts(now), "cell_s": step.total_seconds(),
            "moving": [{"node_id": n, "cells": row, "simulated": ("moving", n) in simulated}
                       for n, row in sorted(moving.items())],
            "bands": [{"node_id": n, "band": b, "cells": row, "simulated": ("band", n, b) in simulated}
                      for (n, b), row in sorted(bands.items())],
            "cameras": cameras, "devices": devices}
