"""When something that is not registered was on a node's network, and where the node was then (ADR-0048).

It says when, how many at once and the node's own position. Nothing tells one unrecognized device from another, so
nothing here can say that the same one was there twice.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from signalweave_events import format_ts, parse_ts

from .service import CoreService

GAP = timedelta(minutes=11)     # the sensor says it again every 5 minutes: a longer silence ends a stretch
NEAR = timedelta(minutes=2)     # a position measured farther from the time than this does not place a sighting
LIMIT = 2000                    # the newest answers that are read


def _position(core: CoreService, node: str, at: datetime, synthetic: bool) -> tuple[float, float] | None:
    """The node's own fix that is nearest in time. A simulated fix never places a real sighting, nor the reverse."""
    best = None
    for e in core.events("gps.fix", since=format_ts(at - NEAR), until=format_ts(at + NEAR),
                         synthetic=synthetic):
        m = e["metadata"]
        if e["node_id"] != node or m.get("fix") not in ("2d", "3d") or "lat" not in m or "lon" not in m:
            continue
        away = abs(parse_ts(e["timestamp"]) - at)
        if best is None or away < best[0]:
            best = (away, (m["lat"], m["lon"]))
    return best[1] if best else None


def sightings(core: CoreService, now: datetime, hours: int) -> dict:
    """`stretches`: each unbroken time with something unrecognized, newest first. `points`: each answer in them that the
    node's position is known for."""
    gone, stretches, points, open_ = core.forgotten_nodes(), [], [], {}
    with core.snapshot():
        said = core.events("presence.unrecognized", since=format_ts(now - timedelta(hours=hours)), limit=LIMIT)
        for e in sorted(said, key=lambda e: parse_ts(e["timestamp"])):
            node, at, m = e["node_id"], parse_ts(e["timestamp"]), e["metadata"]
            if node in gone:
                continue
            synthetic = bool(e["provenance"].get("synthetic"))
            key = (node, e["sensor_id"], synthetic)
            stretch = open_.get(key)
            if stretch and at - parse_ts(stretch["to"]) > GAP:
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
            if where := _position(core, node, at, synthetic):
                if stretch["lat"] is None:
                    stretch["lat"], stretch["lon"] = where
                points.append({"node_id": node, "at": e["timestamp"], "count": int(m["count"]),
                               "lat": where[0], "lon": where[1], "simulated": synthetic})
    stretches.sort(key=lambda s: parse_ts(s["from"]), reverse=True)
    return {"stretches": stretches, "points": points, "more": len(said) >= LIMIT}
