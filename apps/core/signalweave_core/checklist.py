"""The setup checklist: what is left to do before an install watches a real place, read from what core has stored.

Read-only. It states what is there and names the next step; it never pairs a node, makes a login, grants anything or
changes a setting. Every text is a fixed template filled with numbers, dates and ids that core has validated.

A step is about setting up, not about running: a node that is silent today was still connected once, and the "Needs
attention" list is where silence belongs. So a step that is done stays done while its records are kept, and the
checklist does not come back because of an outage.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, tzinfo
from typing import Any

from signalweave_analytics import local_midnight
from signalweave_events import format_ts, parse_ts

from .service import sort_key
from .walktest import WalkTests

CONFIG = "~/sw-edge/edge.toml"  # the path docs/DEPLOYMENT.md uses
# first-run sensor id -> the real adapter type, in the order they are offered; the same as REAL_TYPE in
# signalweave_edge.firstrun (a test compares them: core does not import the edge). Weather has no real adapter.
REAL_TYPE = {"cam": "camera", "gps": "gpsd", "sdr": "sdr"}
WORKING = ("ok", "recovered", "degraded")  # a sensor that has delivered something; not failed, not switched off
STEPS = {
    "node": "A node has connected",
    "real_sensor": "A real sensor has reported",
    "zones": "Zones are drawn for every camera",
    "walk_test": "A walk test was run for every camera",
    "retention": "How long to keep data has been chosen",
    "simulated_data": "No simulated data is left",
}


def _firstrun(rest: str) -> str:
    return f"python -m signalweave_edge.firstrun {rest} --config {CONFIG}"


def _config_id(node: str, sensor: str) -> str:
    """The id of a sensor in the node's own settings file: the node id is put in front of it when the node starts."""
    return sensor.removeprefix(f"{node}-")


def _cameras(c) -> dict[tuple[str, str], str]:
    """Each real camera that has described itself -> when it last did."""
    forgotten = c.forgotten_nodes()
    return {key: e["timestamp"] for key, e in c.latest_sensor_adapters().items()
            if key[0] not in forgotten and e["metadata"].get("vision_events") is True
            and e["metadata"].get("synthetic") is not True}


def _has_zones(c, node: str, sensor: str, described: str) -> bool:
    """A camera reports its zones together with its description, at most once an hour while nothing changes: zones much
    older than the newest description are ones it no longer has."""
    since = sort_key(format_ts(parse_ts(described) - timedelta(hours=1)))
    return c.db.execute("SELECT 1 FROM events WHERE event_type='sensor.zones' AND node_id=? AND sensor_id=? AND ts>=? "
                        "AND zone IS NOT NULL AND synthetic=0 LIMIT 1", (node, sensor, since)).fetchone() is not None


def _simulated(c) -> tuple[int, str, str]:
    """How many simulated events are stored, and the times of the first and the last."""
    n, first, last = c.db.execute("SELECT COALESCE(SUM(synthetic), 0), MIN(CASE WHEN synthetic=1 THEN ts END), "
                                  "MAX(CASE WHEN synthetic=1 THEN ts END) FROM events").fetchone()
    return int(n), first or "", last or ""


def _plural(n: int, what: str) -> str:
    return f"{n} {what}" + ("" if n == 1 else "s")


def _next_simulated(c, sensors: list[dict], n: int, first: str, last: str, tz: tzinfo) -> dict[str, Any]:
    live = [s for s in sensors if s["synthetic"] and not s["stale"]]
    if live:
        s = min(live, key=lambda s: (s["id"] not in REAL_TYPE, s["node"], s["id"]))
        if s["id"] in REAL_TYPE:
            command = _firstrun(f"use {s['id']} {REAL_TYPE[s['id']]}")
            how = "Switch it to the real one"
        else:
            command = _firstrun(f"remove {s['id']}")
            how = "It has no real type, so remove it"
        return {"text": f"The sensor {s['id']} on {s['node']} is still simulated. {how}: run this on that node, then "
                        "restart the node.", "command": command}
    start = parse_ts(first).astimezone(tz).date()
    end = parse_ts(last).astimezone(tz).date() + timedelta(days=1)

    def at(day: date) -> str:
        return sort_key(format_ts(local_midnight(day, tz)))
    (real,) = c.db.execute("SELECT COUNT(*) FROM events WHERE synthetic=0 AND ts>=? AND ts<?",
                           (at(start), at(end))).fetchone()
    text = (f"{_plural(n, 'simulated event')} are still stored. They go by themselves when they reach their age limit. "
            f"To remove them now: Admin, Export or delete, from {start} until {end}.")
    if real:
        text += f" That also deletes the {_plural(real, 'real event')} of those days."
    return {"text": text, "view": "Admin"}


def _next_real_sensor(sensors: list[dict]) -> dict[str, Any]:
    broken = [s for s in sensors if not s["synthetic"]]
    if broken:
        return {"text": f"The real sensor {broken[0]['id']} on {broken[0]['node']} has not delivered anything yet: see "
                        "Needs attention for what to do."}
    ready = [s for s in sensors if s["id"] in REAL_TYPE]
    if not ready:
        return {"text": "Every sensor is simulated and none has a real type of the same name. List what the node has:",
                "command": _firstrun("status")}
    s = min(ready, key=lambda s: (s["stale"], list(REAL_TYPE).index(s["id"]), s["node"]))
    return {"text": f"Every sensor is simulated. Connect the device to {s['node']}, run this on that node, then "
                    "restart the node (docs/DEPLOYMENT.md, Switching a sensor to a real one):",
            "command": _firstrun(f"use {s['id']} {REAL_TYPE[s['id']]}")}


def checklist(c, now: datetime, tz: tzinfo) -> dict[str, Any]:
    """`steps`: each with `done`; `next`: what to do for the first that is not, with the command to run or the `view`
    of the dashboard to open; `cameras`: the real cameras, for the zone editor. The camera steps are left out once
    there is a real sensor and no real camera: that install has nothing to draw zones for."""
    sensors = [{"node": v["node_id"], "id": _config_id(v["node_id"], key.rsplit("/", 1)[-1]), **v}
               for key, v in sorted(c.sensor_status(now).items())]
    nodes = c.node_status(now)
    cameras = _cameras(c)
    bare = [key for key, at in sorted(cameras.items()) if not _has_zones(c, *key, at)]
    walked = WalkTests(c).walked(now)
    unwalked = [key for key in sorted(cameras) if key not in walked]
    simulated, first, last = _simulated(c)
    done = {
        "node": bool(nodes),
        "real_sensor": any(not s["synthetic"] and s["reported_state"] in WORKING for s in sensors),
        "zones": bool(cameras) and not bare,
        "walk_test": bool(cameras) and not unwalked,
        "retention": c.db.execute("SELECT 1 FROM settings WHERE key='retention_days'").fetchone() is not None,
        "simulated_data": simulated == 0,
    }
    if done["real_sensor"] and not cameras:
        del done["zones"], done["walk_test"]
    todo = next((step for step, ok in done.items() if not ok), None)
    step: dict[str, Any] | None = None
    if todo == "node":
        step = {"text": "On the computer the sensors are plugged into, write its first settings file, then start the "
                        "node (docs/DEPLOYMENT.md, First run). Use the node name that its login was made for.",
                "command": _firstrun("init --node-id node-1")}
    elif todo == "real_sensor":
        step = _next_real_sensor(sensors)
    elif todo in ("zones", "walk_test") and not cameras:  # cannot come first: without a camera they are left out
        step = {"text": "Connect a real camera first."}
    elif todo == "zones":
        node, sensor = bare[0]
        if any(n["node_id"] == node and n["remote_settings"] is False for n in nodes):
            step = {"text": f"{node} does not take settings from the dashboard. Add the zones of {sensor} to its block "
                            "in the node's edge.toml, then restart the node."}
        else:
            step = {"text": f"Under Property zones below, choose {node}/{sensor}, press Edit zones, draw at least one "
                            "zone and send it to the node.", "view": "Overview"}
    elif todo == "walk_test":
        node, sensor = unwalked[0]
        step = {"text": f"Under Property zones below, choose {node}/{sensor}, press Start walk test and walk through "
                        "every zone within five minutes.", "view": "Overview"}
    elif todo == "retention":
        step = {"text": "In Admin, Privacy controls, choose a retention level and press Apply. Applying the level you "
                        "already have counts as a choice.", "view": "Admin"}
    elif todo == "simulated_data":
        step = _next_simulated(c, sensors, simulated, first, last, tz)
    return {"complete": todo is None,
            "steps": [{"id": k, "title": STEPS[k], "done": ok} for k, ok in done.items()],
            "next": step and {"step": todo, "command": None, "view": None, **step},
            "cameras": [{"node_id": n, "sensor_id": s, "zones": (n, s) not in bare} for n, s in sorted(cameras)]}
