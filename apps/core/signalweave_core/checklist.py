"""The setup checklist: what is left to do before an install watches a real place, read from what core has stored.

Read-only. It states what is there and names the next step; it never pairs a node, makes a login, grants anything or
changes a setting. Every text is a fixed template filled with numbers, dates and ids that core has validated.

A step is about setting up, not about running: a node that is silent today was still connected once, and the "Needs
attention" list is where silence belongs. So a step that is done stays done while its records are kept, and the
checklist does not come back because of an outage.
"""
from __future__ import annotations

from datetime import datetime, timedelta, tzinfo
from typing import Any

from signalweave_events import format_ts, parse_ts
from signalweave_events.commands import ABSENT
from signalweave_events.privacy import EVENT_TYPES

from .cameras import OPERATING
from .service import sort_key
from .walktest import WalkTests

PI = "user@pi"  # what the reader replaces with the address of their Pi (docs/INSTALL.md)
# first-run sensor id -> the real adapter type, in the order they are offered; the same as REAL_TYPE in
# signalweave_edge.firstrun (a test compares them: core does not import the edge). Weather has no real adapter.
REAL_TYPE = {"cam": "camera", "gps": "gpsd", "sdr": "sdr"}
# what a simulated sensor calls its adapter -> the real type that replaces it, whatever the sensor's id is
REAL_FOR = {"sim-vision": "camera", "sim-gps": "gpsd", "sim-sdr": "sdr"}
# what a sensor observed, as opposed to what the node says about the sensor or about itself
READINGS = tuple(sorted(t for t in EVENT_TYPES if t not in OPERATING and not t.startswith("audit.")))
STEPS = {
    "node": "A node has connected",
    "real_sensor": "A real sensor has reported",
    "zones": "Zones are drawn for every camera",
    "walk_test": "A walk test was run for every camera",
    "retention": "How long to keep data has been chosen",
    "simulated_data": "No simulated data is left",
}


def _sensor(node: str | None, rest: str) -> str:
    return f"python3 scripts/pi_deploy.py sensor {rest}" + (f" --node {node}" if node else "") + f" --host {PI}"


def _use(s: dict[str, Any]) -> str:
    return _sensor(s["node"], f"use {s['id']} {s['type']}")


def _choose(s: dict[str, Any], names: list[str]) -> dict[str, Any]:
    """The same step without a terminal, for a sensor whose node offers it (ADR-0031): the page makes buttons of it."""
    return {"choose": {"node_id": s["node"], "sensor_id": s["sensor"], "options": names}}


AGAIN = " It was tried before, and the node went back because it kept crashing: look at the device first."


def _config_id(node: str, sensor: str) -> str:
    """The id of a sensor in the node's own settings file: the node id is put in front of it when the node starts."""
    return sensor.removeprefix(f"{node}-")


def _sensors(c, now: datetime) -> list[dict[str, Any]]:
    """Every sensor that has reported or described itself, by node and id. `real` and `type` (the real adapter type for
    it, or None) go by its newest description: a sensor that was just switched has not sent anything else yet."""
    forgotten = c.forgotten_nodes()
    said = {key: e["metadata"] for key, e in c.latest_sensor_adapters().items() if key[0] not in forgotten}
    status = {(v["node_id"], key.rsplit("/", 1)[-1]): v for key, v in c.sensor_status(now).items()}
    offered = c.sensor_options()
    out = []
    for node, sensor in sorted({*said, *status}):
        choices = offered.get((node, sensor), [])
        if any(o["option"] == ABSENT and o["chosen"] for o in choices):
            continue  # it was chosen that there is none
        v, meta = status.get((node, sensor)), said.get((node, sensor))
        sid = _config_id(node, sensor)
        if meta is None:  # its description was deleted, or has reached its age limit: its id is all there is
            real, kind = not v["synthetic"], REAL_TYPE.get(sid)
        else:
            real = meta.get("synthetic") is not True
            kind = "camera" if meta.get("vision_events") is True else REAL_FOR.get(meta.get("adapter"))
        out.append({"node": node, "sensor": sensor, "id": sid, "real": real, "type": kind,
                    "state": v and v["reported_state"], "stale": v is not None and v["stale"],
                    "offers": [o["option"] for o in choices if o["adapter"] and o["synthetic"] is False],
                    "absent": any(o["option"] == ABSENT for o in choices),
                    "gave_up": any(o["fallback"] for o in choices)})
    return out


def _delivered(c) -> bool:
    """Some real sensor has worked at some time: a reading is stored, or a report that it works. Not the first "ok"
    after a start: a camera sends that before it has a picture. Asked by event type, which an index answers without
    reading the simulated events."""
    apart = [*c.forgotten_nodes(), ""]
    known = f"synthetic=0 AND node_id NOT IN ({','.join('?' * len(apart))}) "
    state, started = (c.storage.jtext("body", f"metadata.{key}") for key in ("state", "started"))
    return any(c.db.execute(f"SELECT 1 FROM events WHERE {where} LIMIT 1", args).fetchone() for where, args in (
        (f"event_type IN ({','.join('?' * len(READINGS))}) AND {known}", (*READINGS, *apart)),
        (f"event_type='sensor.health' AND {known} AND {state} IN ('ok', 'recovered') "
         f"AND COALESCE(CAST({started} AS TEXT), '') NOT IN ('1', 'true')", apart)))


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
    live = [s for s in sensors if not s["real"] and s["state"] and not s["stale"]]
    if live:
        s = min(live, key=lambda s: (not (s["offers"] or s["absent"]), s["type"] is None))
        if s["offers"]:
            return {"text": f"The sensor {s['id']} on {s['node']} is still simulated. Connect the device, then choose "
                            "the real one here." + (AGAIN if s["gave_up"] else ""), **_choose(s, s["offers"])}
        if s["absent"] and not s["type"]:
            return {"text": f"The sensor {s['id']} on {s['node']} is still simulated and has no real type. Choose here "
                            "that there is none.", **_choose(s, [ABSENT])}
        if s["type"]:
            command, how = _use(s), "Switch it to the real one"
            if s["type"] == "camera" and any(o["real"] and o["node"] == s["node"] and o["type"] == "camera"
                                             for o in sensors):  # `use` takes the first camera of the computer
                how += " (another camera there is real already, so add --set source=1, or the number of this one)"
        elif not any(o["node"] == s["node"] and o is not s for o in sensors):
            # never the command to remove the node: a real sensor of it may only have been silent since a deletion
            return {"text": f"{s['node']} shows only the simulated sensor {s['id']}. Give it a real one, or remove the "
                            "node if it is not needed (docs/INSTALL.md). This lists its sensors: run it in the "
                            f"server's SignalWeave folder, with your Pi's address for {PI}.",
                    "command": _sensor(s["node"], "list")}
        else:
            command, how = _sensor(s["node"], f"remove {s['id']}"), "It has no real type, so remove it"
        return {"text": f"The sensor {s['id']} on {s['node']} is still simulated. {how}: run this in the server's "
                        f"SignalWeave folder, with your Pi's address for {PI}.", "command": command}
    start = parse_ts(first).astimezone(tz).date()
    end = parse_ts(last).astimezone(tz).date() + timedelta(days=1)
    # Never all events of those days: on the day of the set-up they are also what the real sensors have said about
    # themselves, and without that the steps before this one, the sensor lists and the zones are gone.
    return {"text": f"Still stored: {_plural(n, 'simulated event')}. Simulated data goes by itself at its age limit. "
                    f"To remove it now: Admin, Export or delete, from {start} until {end}, tick \"Delete simulated "
                    "events only\" and press Delete. Real events are kept.", "view": "Admin"}


def _next_real_sensor(sensors: list[dict]) -> dict[str, Any]:
    waiting = next((s for s in sensors if s["real"]), None)  # none has delivered: this step is not done
    if waiting:
        name = f"The real sensor {waiting['id']} on {waiting['node']}"
        if waiting["state"] == "disabled":
            return {"text": f"{name} is switched off and has not delivered anything yet. Switch it on in Admin, under "
                            "Sensors and their adapters.", "view": "Admin"}
        if waiting["state"] in (None, "ok") and not waiting["stale"]:
            return {"text": f"{name} has not delivered anything yet. After a start that can take several minutes. If "
                            "it stays like this, check that the device is connected to the node."}
        return {"text": f"{name} has not delivered anything yet: see Needs attention for what to do."}
    ready = [s for s in sensors if s["type"]]
    if not ready:
        return {"text": "Every sensor is simulated and none of them has a real type. List what the node has:" if sensors
                else "The node has not described any sensor yet. List what it has:",
                "command": _sensor(min((s["node"] for s in sensors), default=None), "list")}
    s = min(ready, key=lambda s: (s["stale"], not s["offers"], list(REAL_TYPE.values()).index(s["type"]), s["node"]))
    if s["offers"]:
        return {"text": f"Every sensor is simulated. Connect the device of the sensor {s['id']} to {s['node']}, then "
                        "choose the real one here." + (AGAIN if s["gave_up"] else ""), **_choose(s, s["offers"])}
    return {"text": f"Every sensor is simulated. Connect the device to {s['node']} and run this in the "
                    f"server's SignalWeave folder, with your Pi's address for {PI} (docs/INSTALL.md, Real sensors).",
            "command": _use(s)}


def checklist(c, now: datetime, tz: tzinfo) -> dict[str, Any]:
    """`steps`: each with `done`; `next`: what to do for the first that is not, with the command to run or the `view`
    of the dashboard to open; `cameras`: the real cameras, for the zone editor. The camera steps are left out once
    there is a real sensor and no real camera: that install has nothing to draw zones for."""
    sensors = _sensors(c, now)
    nodes = c.node_status(now)
    cameras = _cameras(c)
    bare = [key for key, at in sorted(cameras.items()) if not _has_zones(c, *key, at)]
    walked = WalkTests(c).walked(now)
    unwalked = [key for key in sorted(cameras) if key not in walked]
    simulated, first, last = _simulated(c)
    done = {
        "node": bool(nodes),
        "real_sensor": _delivered(c),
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
        step = {"text": "Install the Pi that the sensors are plugged into: run this in the server's SignalWeave "
                        f"folder, with your Pi's address for {PI} and the node name that its login was made for "
                        "(docs/INSTALL.md).", "command": f"python3 scripts/pi_deploy.py --node porch --host {PI}"}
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
            step = {"text": f"Under Zones and lines below, choose {node}/{sensor}, press Edit zones and lines, "
                            "draw at least one zone and send it to the node.", "view": "Overview"}
    elif todo == "walk_test":
        node, sensor = unwalked[0]
        step = {"text": f"Under Zones and lines below, choose {node}/{sensor}, press Start walk test and walk through "
                        "every zone within five minutes.", "view": "Overview"}
    elif todo == "retention":
        step = {"text": "In Admin, Privacy controls, choose a retention level and press Apply. Applying the level you "
                        "already have counts as a choice.", "view": "Admin"}
    elif todo == "simulated_data":
        step = _next_simulated(c, sensors, simulated, first, last, tz)
    if step and (choose := step.get("choose")) and c.pending_touches(
            choose["node_id"], {"options": {choose["sensor_id"]: ""}, "adapters": {choose["sensor_id"]: {}}}):
        step = {"text": f"A change of {choose['sensor_id']} waits for {choose['node_id']} to answer. See its result in "
                        "Admin, under Sensors and their adapters.", "view": "Admin"}
    return {"complete": todo is None,
            "steps": [{"id": k, "title": STEPS[k], "done": ok} for k, ok in done.items()],
            "next": step and {"step": todo, "command": None, "view": None, "choose": None, **step},
            "cameras": [{"node_id": n, "sensor_id": s, "zones": (n, s) not in bare} for n, s in sorted(cameras)]}
