"""When something that is not registered was on a node's network, and where the node was then (ADR-0048).

It says when, how many at once and the node's own position. Nothing tells one unrecognized device from another, so
nothing here can say that the same one was there twice.
"""
from __future__ import annotations

from bisect import bisect_left
from datetime import datetime, timedelta

from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import redact

from .coverage import Scope, coverage
from .service import CoreService

GAP = timedelta(minutes=11)     # the sensor says it again every 5 minutes: a longer silence ends a stretch
NEAR = timedelta(minutes=2)     # a position measured farther from the time than this does not place a sighting
STRETCHES, POINTS = 500, 2000   # the newest of each that are given


def _fixes(core: CoreService, times: list[datetime]) -> dict[tuple, list]:
    """(node, simulated) -> its own positions near the given times, in time order. Only those are read: a month of a
    GPS is far more than is needed, and most times there is nothing to place."""
    windows: list[list[datetime]] = []
    for at in sorted(times):
        if windows and at - NEAR <= windows[-1][1]:
            windows[-1][1] = at + NEAR
        else:
            windows.append([at - NEAR, at + NEAR])
    out: dict[tuple, list] = {}
    for start, end in windows:
        for e in core.events("gps.fix", since=format_ts(start), until=format_ts(end + timedelta(seconds=1))):
            m = e["metadata"]
            if m.get("fix") in ("2d", "3d") and "lat" in m and "lon" in m:
                key = (e["node_id"], bool(e["provenance"].get("synthetic")))
                out.setdefault(key, []).append((parse_ts(e["timestamp"]), m["lat"], m["lon"]))
    for found in out.values():
        found.sort()
    return out


def _position(found: list, at: datetime) -> tuple[float, float] | None:
    """The fix that is nearest in time, if it is near enough."""
    i = bisect_left(found, (at,))
    near = min(found[max(0, i - 1):i + 1], key=lambda f: abs(f[0] - at), default=None)
    return (near[1], near[2]) if near and abs(near[0] - at) <= NEAR else None


def _presence_sensors(core: CoreService, gone: set[str]) -> tuple[set, set]:
    """(all presence sensors still on record, those of which an answer about unrecognized devices is stored). One is on
    record by an event of it, or by what it last said it is: a sensor that died before it saw anything has only that."""
    rows = core.db.execute("SELECT DISTINCT node_id, sensor_id, event_type FROM events "
                           "WHERE event_type>='presence.' AND event_type<'presence/'").fetchall()
    said_so = {key for key, e in core.latest_sensor_adapters().items() if e["metadata"].get("adapter") == "presence"}
    every = {(n, s) for n, s, _ in rows} | said_so
    answered = {(n, s) for n, s, kind in rows if kind == "presence.unrecognized"}
    return {k for k in every if k[0] not in gone}, answered


def sightings(core: CoreService, now: datetime, hours: int) -> dict:
    """`stretches`: each unbroken time with something unrecognized, newest first. `points`: each answer in them that the
    node's position is known for. `coverage`: when the presence sensors were reporting, also one that sent nothing in
    this period. `no_answer`: those of them of which no such answer is stored, so they may not look for unrecognized
    devices. That a sensor reported does not show that it was set to, or that it could see a device."""
    gone, stretches, points, open_ = core.forgotten_nodes(), [], [], {}
    with core.snapshot():
        said = core.events("presence.unrecognized", since=format_ts(now - timedelta(hours=hours)))  # all of the period
        every, answered = _presence_sensors(core, gone)
        sensors = tuple(sorted(every))
        seen = coverage(core, now - timedelta(hours=hours), now, now,
                        Scope(("presence.unrecognized",), sensors=sensors))
        # no stretch goes on over a time in which its sensor is known not to have watched
        out_of = {k: [(s.start, s.end) for s in v if s.state == "not_watched"] for k, v in seen.sensors.items()}
        fixes = _fixes(core, [parse_ts(e["timestamp"]) for e in said if e["metadata"]["present"]])
        for e in sorted(said, key=lambda e: parse_ts(e["timestamp"])):
            node, at, m = e["node_id"], parse_ts(e["timestamp"]), e["metadata"]
            if node in gone:
                continue
            synthetic = bool(e["provenance"].get("synthetic"))
            key = (node, e["sensor_id"], synthetic)
            stretch = open_.get(key)
            if stretch and (at - (last := parse_ts(stretch["to"])) > GAP or any(
                    a < at and b > last for a, b in out_of.get((redact(node)[:64], redact(e["sensor_id"])[:64]), []))):
                stretch = open_.pop(key) and None
            if not m["present"]:
                open_.pop(key, None)
                continue
            if stretch is None:
                stretch = {"node_id": node, "from": e["timestamp"], "to": e["timestamp"], "most": 0,
                           "lat": None, "lon": None, "simulated": synthetic}
                stretches.append(stretch)
                open_[key] = stretch
            stretch["to"], stretch["most"] = e["timestamp"], max(stretch["most"], int(m["count"]))
            if where := _position(fixes.get((node, synthetic), []), at):
                if stretch["lat"] is None:
                    stretch["lat"], stretch["lon"] = where
                points.append({"node_id": node, "at": e["timestamp"], "count": int(m["count"]),
                               "lat": where[0], "lon": where[1], "simulated": synthetic})
    stretches.sort(key=lambda s: parse_ts(s["from"]), reverse=True)
    return {"stretches": stretches[:STRETCHES], "points": points[-POINTS:],
            "more": len(stretches) > STRETCHES or len(points) > POINTS, "coverage": seen.as_json(),
            "no_answer": [{"node_id": redact(n)[:64], "sensor_id": redact(s)[:64]}
                          for n, s in sorted(every - answered)]}
