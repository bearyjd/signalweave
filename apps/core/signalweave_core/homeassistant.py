"""Optional Home Assistant MQTT discovery: a few aggregate states, nothing event-level.

Format per https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery. Tested against the
broker and the documented format only, not against a running Home Assistant.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from signalweave_analytics import arrivals_by_day, baseline_drift, incomplete_days, local_time
from signalweave_events import format_ts

from .advisories import cert_items, drift_item, restart_loops
from .attention import Attention
from .attention import reference as attention_reference
from .service import CoreService

DEVICE = {"identifiers": ["signalweave"], "name": "SignalWeave"}
PREFIX = "signalweave/v1/state"
SENSORS = {"arrivals_today": "Vehicle arrivals today", "vehicles_present": "Vehicles present",
           "silent_sensors": "Silent real sensors", "data_source": "Data source"}
# What the needs-attention list says (counts of what a person sees: ignored items and maintenance are not counted),
# as plain numbers. Not the items' text: nothing a node wrote, and no node or sensor name, reaches Home Assistant.
ATTENTION_SENSORS = {"attention_errors": "Problems needing attention", "attention_warnings": "Warnings",
                     "in_maintenance": "Nodes and sensors in maintenance",
                     "restart_loops": "Nodes restarting in a loop",
                     "advisories": "Advisories (worth a look)"}
ATTENTION_PROBLEM = "needs_attention"  # a binary_sensor (device_class problem): on while any problem is standing


DRIFT_KEPT_S = 300.0  # the drift reads months of arrivals: kept this long (monotonic), as the dashboard keeps it
_drift: dict = {"at": None, "core": None, "tz": None, "value": None}


def drift_for(core: CoreService, now: datetime, tz: ZoneInfo) -> dict:
    """The same baseline-drift result the dashboard shows (real arrivals, last 120 days); a failure is 'not enough'."""
    held = _drift["at"]
    same = _drift["core"] is core and _drift["tz"] == str(tz)  # the object itself, not its id, which can be reused
    if held is not None and same and 0 <= time.monotonic() - held < DRIFT_KEPT_S:
        return _drift["value"]
    try:
        since = format_ts(now - timedelta(days=120))
        evs = core.events(prefix="vision.", since=since, synthetic=False) + core.camera_health_brief(since,
                                                                                                    synthetic=False)
        skip = incomplete_days(evs, tz, now=now, retired=core.forgotten_since())
        value = baseline_drift(arrivals_by_day(evs, tz), skip, today=now.astimezone(tz).date())
    except Exception:  # noqa: BLE001 - an extra check must never stop the other states
        logging.getLogger("signalweave.core").exception("the baseline drift check failed")
        value = {"status": "not_enough_data"}
    _drift.update(at=time.monotonic(), core=core, tz=str(tz), value=value)
    return value


def data_source(core: CoreService, now: datetime) -> str:
    """Which kind of data the other states rest on, since they count real events only."""
    c = core.synthetic_counts(format_ts(now - timedelta(days=2)), prefix="")
    if c["real"] and c["simulated"]:
        return "mixed"
    return "real" if c["real"] else "simulated only" if c["simulated"] else "none"


def messages(core: CoreService, now: datetime, tz: ZoneInfo) -> list[tuple[str, str]]:
    """Retained (topic, payload) pairs: discovery configs followed by current states."""
    evs = core.events(prefix="vision.vehicle.", since=format_ts(now - timedelta(days=2)),
                      synthetic=False)  # simulated visits must not drive automations
    today = now.astimezone(tz).date()
    values = {
        "arrivals_today": arrivals_by_day([e for e in evs if local_time(e, tz).date() == today], tz)
        .get(today.isoformat(), 0),
        "vehicles_present": core.vehicles_present(now, synthetic=False),
        # simulated sensors are not real ones that went quiet
        "silent_sensors": sum(s["stale"] for s in core.sensor_status(now).values() if not s["synthetic"]),
        "data_source": data_source(core, now),
    }
    report = Attention(core).report(attention_reference(core, now))
    # only a whole node in maintenance quiets its advisories, not one sensor of it
    quiet = (Attention(core).silent_nodes()
             | {m["node"] for m in report["maintenance"] if m["node"] and m["sensor"] is None})
    loops = restart_loops(core.node_status(attention_reference(core, now)), quiet)
    values |= {"attention_errors": report["counts"]["error"], "attention_warnings": report["counts"]["warning"],
               "in_maintenance": report["counts"]["maintenance"],
               "restart_loops": len(loops)}
    values["advisories"] = len(loops) + len(drift_item(drift_for(core, now, tz))) + len(cert_items(os.environ, now))
    out = []
    for key, name in {**SENSORS, **ATTENTION_SENSORS}.items():
        uid = f"signalweave_{key}"
        out.append((f"homeassistant/sensor/{uid}/config", json.dumps(
            {"name": name, "unique_id": uid, "state_topic": f"{PREFIX}/{key}", "device": DEVICE})))
        out.append((f"{PREFIX}/{key}", str(values[key])))
    uid = f"signalweave_{ATTENTION_PROBLEM}"
    out.append((f"homeassistant/binary_sensor/{uid}/config", json.dumps(
        {"name": "Needs attention", "unique_id": uid, "device_class": "problem",
         "state_topic": f"{PREFIX}/{ATTENTION_PROBLEM}", "device": DEVICE})))
    # an advisory is on the dashboard's "Worth a look" list: this signal is on while anything there or above it stands
    standing = values["attention_errors"] or values["attention_warnings"] or values["advisories"]
    out.append((f"{PREFIX}/{ATTENTION_PROBLEM}", "ON" if standing else "OFF"))
    latest: dict[str, dict] = {}
    newest: dict[str, dict] = {}  # from any node: a withdrawal is not undone by forgetting the node that sent it
    forgotten = core.forgotten_nodes()
    for e in core.events("presence.enrolled_device", synthetic=False):
        newest[e["metadata"]["enrollment_ref"]] = e["metadata"]
        if e["node_id"] not in forgotten:
            latest[e["metadata"]["enrollment_ref"]] = e["metadata"]
    for ref in sorted(newest):
        meta = None if newest[ref].get("withdrawn") else latest.get(ref)
        uid = f"signalweave_presence_{ref}"
        config_topic, state_topic = f"homeassistant/binary_sensor/{uid}/config", f"{PREFIX}/presence/{ref}"
        # an empty retained message removes the entity and its last state: a device whose newest report from any node
        # is a withdrawal, or one that only forgotten nodes reported (not current; back when a node reports it again)
        if meta is None or meta.get("withdrawn"):
            out += [(config_topic, ""), (state_topic, "")]
            continue
        out.append((config_topic, json.dumps(
            {"name": f"{ref} home", "unique_id": uid, "device_class": "presence",
             "state_topic": state_topic, "device": DEVICE})))
        out.append((state_topic, "ON" if meta["present"] else "OFF"))
    return out
