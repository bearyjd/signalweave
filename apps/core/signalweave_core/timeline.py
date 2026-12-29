"""One period in equal cells: whether the box moved, how loud each radio band was, what each camera zone and line
counted and which registered devices were there (ADR-0049). Operators only. A cell that nothing was known of says so;
it is never shown as quiet, standing or away. Nothing here joins one row to another: a person does that."""
from __future__ import annotations

from datetime import datetime, timedelta

from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import redact

from . import cameras as camera_list
from . import storagewatch
from .coverage import COUNTED, CROSSED, Coverage, Scope, coverage
from .service import CoreService

CELLS = 96
RADIO_CHANGES = ("radio_settings", "radio_software")
VISITS = tuple(f"vision.{kind}.entered" for kind in ("vehicle", "person", "animal", "package")) + (
    "vision.person.detected",)
PRESENCE = "presence.enrolled_device"
SLACK = timedelta(seconds=1)  # times are stored by the second
HOLD = timedelta(minutes=3)  # a receiver reports every minute: this long a "standing" speaks for itself and no longer


def _covers(spans: list[tuple[datetime, datetime]], a: datetime, b: datetime) -> bool:
    """Whether the spans, in order, leave nothing of a..b out."""
    for start, end in spans:
        if start <= a + SLACK and end > a:
            a = end
    return a >= b - SLACK


def _camera_cells(seen: Coverage, key: tuple, start: datetime, step: timedelta, now: datetime) -> list:
    """Per cell: None (no camera then), "watched" (for all of it), "noted" (watched, but its view was not as it should
    be), "not_watched" or "unknown"."""
    stretches = seen.sensors.get(key, [])
    good = [(s.start, s.end) for s in stretches if s.state == "watched"]
    notes = [n for n in seen.notes if key in n.sensors]
    cells: list = [None] * CELLS
    for i in range(CELLS):
        a, b = start + step * i, min(start + step * (i + 1), now)
        touching = [s for s in stretches if s.start < b and s.end > a]
        if not touching:
            continue
        if any(s.state == "not_watched" for s in touching):
            cells[i] = "not_watched"
        elif not _covers(good, a, b):
            cells[i] = "unknown"
        else:
            cells[i] = "noted" if any(n.start < b and n.end > a for n in notes) else "watched"
    return cells


def timeline(core: CoreService, now: datetime, hours: int) -> dict:
    step = timedelta(hours=hours) / CELLS
    start = now - step * CELLS
    since = format_ts(start)
    gone = core.forgotten_nodes()

    def cell(at: datetime) -> int | None:
        return min(CELLS - 1, int((at - start) / step)) if start <= at <= now else None

    def read(kind: str, begin: str | None = since, **more):
        for e in core.events(kind, since=begin, **more):
            if e["node_id"] not in gone:
                yield e

    with core.snapshot():
        simulated = {(e["node_id"], e["sensor_id"]) for e in read("sensor.health", synthetic=True)}

        bands: dict[tuple, list] = {}
        heard: dict[tuple, set] = {}  # the radios behind each row
        for e in read("rf.band_power"):
            i, m = cell(parse_ts(e["timestamp"])), e["metadata"]
            if i is None:
                continue
            # A test plugin may use the same node, sensor and band labels as a live feed.
            key = (e["node_id"], m["band"], bool(e["provenance"].get("synthetic")))
            heard.setdefault(key, set()).add(camera_list.named(e["node_id"], e["sensor_id"]))
            row = bands.setdefault(key, [None] * CELLS)
            row[i] = m["power_dbm"] if row[i] is None else max(row[i], m["power_dbm"])

        # the box: only reports of a receiver that had a fix say anything. Without one the node's `moving` is what it
        # held before (ADR-0046), and a report without `moving` is from a node that does not know yet.
        fixes: dict[tuple, list] = {}
        for e in read("gps.fix", format_ts(start - HOLD)):
            m = e["metadata"]
            fixes.setdefault((e["node_id"], e["sensor_id"]), []).append(
                (parse_ts(e["timestamp"]), m.get("moving") if m.get("fix") in ("2d", "3d") else None))
            if e["provenance"].get("synthetic"):
                simulated.add(("moving", e["node_id"]))
        up: dict[tuple, list] = {}
        if fixes:
            ran = coverage(core, start - HOLD, now, now, Scope(("gps.fix",), sensors=tuple(sorted(fixes))))
            up = {k: [(s.start, s.end) for s in v if s.state == "watched"] for k, v in ran.sensors.items()}
        moving: dict[str, list] = {}  # node -> cells: None not known, True moved, False stood
        for key, said in sorted(fixes.items()):
            said.sort(key=lambda s: s[0])
            # "standing" speaks until the next report, but not for long; "moving" never says anything of standing
            stood = [(at, min(after, at + HOLD)) for (at, value), (after, _) in
                     zip(said, [*said[1:], (now, None)], strict=True) if value is False]
            row = moving.setdefault(key[0], [None] * CELLS)
            for i in range(CELLS):
                a, b = start + step * i, min(start + step * (i + 1), now)
                inside = [value for at, value in said if a <= at < b or (i == CELLS - 1 and at == now)]
                if True in inside:
                    row[i] = True
                elif row[i] is None and None not in inside and _covers(stood, a, b) and _covers(up.get(key, []), a, b):
                    row[i] = False  # it stood for all of the cell, as far as can be told

        # cameras: a row for each zone and line, each with what was watched of that one
        counted: dict[tuple, list] = {}
        for kinds in (VISITS, CROSSED):
            for kind in kinds:
                for e in read(kind):
                    i = cell(parse_ts(e["timestamp"]))
                    if i is None:
                        continue
                    what = "line" if kind in CROSSED else "zone"
                    key = (e["node_id"], e["sensor_id"], what, e.get("zone") or "")
                    counted.setdefault(key, [0] * CELLS)[i] += 1
                    if e["provenance"].get("synthetic"):
                        simulated.add(key[:2])
        # radios: only what changed of their settings (their levels say for themselves when nothing was measured)
        radio_changes = []
        retuned: dict[tuple, set] = {}  # radio and source class -> cells
        for synthetic in (False, True):
            radios = coverage(core, start, now, now, Scope(("rf.band_power",), others=True, synthetic=synthetic))
            for c in radios.changes:
                if c["what"] in RADIO_CHANGES and (i := cell(parse_ts(c["at"]))) is not None:
                    retuned.setdefault((c["node_id"], c["sensor_id"], synthetic), set()).add(i)
                    radio_changes.append({**c, "simulated": synthetic})

        everything = coverage(core, start, now, now, Scope(COUNTED, any_kind=True))
        keys = {k for k in everything.sensors if k[0] not in gone} | {k[:2] for k in counted}
        cameras = []
        for node, sensor in sorted(keys):
            own = coverage(core, start, now, now, Scope(COUNTED, node=node, sensor=sensor, any_kind=True))
            names = {("zone", z) for z in own.to_list} | {("line", z) for z in own.lines_to_list}
            names |= {k[2:] for k in counted if k[:2] == (node, sensor)}
            changed = [(i, c) for c in own.changes if (i := cell(parse_ts(c["at"]))) is not None]
            rows = []
            for what, name in sorted(names, key=lambda n: (n[0] != "zone", n[1])):
                seen = own if not name else coverage(core, start, now, now, Scope(
                    CROSSED if what == "line" else COUNTED, node=node, sensor=sensor, zone=name, any_kind=True))
                rows.append({"zone": name, "line": what == "line",
                             "counts": counted.get((node, sensor, what, name), [0] * CELLS),
                             "watched": _camera_cells(seen, (node, sensor), start, step, now),
                             # a change of the camera, or of this zone or line
                             "changed": sorted({i for i, c in changed if c["zone"] is None or (
                                 c["zone"] == name and c["what"].startswith("line_") == (what == "line"))})})
            cameras.append({"node_id": node, "sensor_id": sensor,
                            "watched": _camera_cells(own, (node, sensor), start, step, now), "zones": rows,
                            "changed": sorted({i for i, _ in changed}), "simulated": (node, sensor) in simulated})

        # registered devices: a state holds only while its sensor was running without a break since it was said
        presence: dict[tuple, list] = {}
        for e in read(PRESENCE, None):  # all that is kept: the state at the start is from before
            m = e["metadata"]
            key = (e["node_id"], e["sensor_id"], m["enrollment_ref"], bool(e["provenance"].get("synthetic")))
            presence.setdefault(key, []).append(
                (parse_ts(e["timestamp"]), None if m.get("withdrawn") else m["present"]))
        running: dict[tuple, list] = {}
        if presence:
            first = min(at for said in presence.values() for at, _ in said)
            for synthetic in {k[3] for k in presence}:
                sensors = tuple(sorted({k[:2] for k in presence if k[3] == synthetic}))
                ran = coverage(core, min(first, start), now, now, Scope(
                    (PRESENCE,), sensors=sensors, synthetic=synthetic))
                for k, spans in ran.sensors.items():
                    running[(*k, synthetic)] = [(s.start, s.end) for s in spans if s.state == "watched"]

    devices = []
    for (node, sensor, ref, synthetic), said in sorted(presence.items()):
        said.sort(key=lambda s: s[0])
        if said[-1][1] is None:  # withdrawn: nothing of it is shown
            continue
        cells, before, i = [None] * CELLS, None, 0
        ran = running.get((node, sensor, synthetic), [])
        for n in range(CELLS):
            a, b = start + step * n, min(start + step * (n + 1), now)
            while i < len(said) and said[i][0] <= a:
                before = said[i]
                i += 1
            inside = [value for at, value in said[i:] if at <= b]
            # "there" for any of the cell; "not there" only if that was known for all of it
            if True in inside or (before and before[1] is True and _covers(ran, before[0], a)):
                cells[n] = True
            elif before and before[1] is False and _covers(ran, before[0], b):
                cells[n] = False
        # Count reports of presence in this window. Silence never creates a second visit.
        episodes, active = 0, False
        for at, value in said:
            if start <= at <= now:
                if value and not active:
                    episodes += 1
                active = value is True
        devices.append({"node_id": node, "sensor_id": sensor, "ref": ref, "present": cells,
                        "episodes": episodes, "simulated": synthetic})

    # what any node of a row lost: lost events have no time of their own, so they are put in no cell
    shown = {redact(n)[:64] for n in [*moving, *(k[0] for k in bands), *(c["node_id"] for c in cameras),
                                      *(d["node_id"] for d in devices)]}
    losses = [{"node_id": x["node"], "lost": x["lost"], "damaged": x["damaged"]}
              for x in storagewatch.recent_losses(core, now) if redact(x["node"])[:64] in shown]

    said = everything.as_json()
    more = [c for c in radio_changes if c not in said["changes"]]
    said["changes"] = sorted([*said["changes"], *more], key=lambda c: parse_ts(c["at"]), reverse=True)

    return {"coverage": {**said, "losses": losses},
            "start": since, "end": format_ts(now), "cell_s": step.total_seconds(),
            "moving": [{"node_id": n, "cells": row, "simulated": ("moving", n) in simulated}
                       for n, row in sorted(moving.items())],
            "bands": [{"node_id": n, "band": b, "cells": row, "simulated": synthetic,
                       "changed": sorted({i for radio in heard[n, b, synthetic]
                                          for i in retuned.get((*radio, synthetic), ())})}
                      for (n, b, synthetic), row in sorted(bands.items())],
            "cameras": cameras, "devices": devices}
