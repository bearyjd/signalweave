"""Optional Home Assistant MQTT discovery: a few aggregate states, nothing event-level.

Format per https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery. Tested against the
broker and the documented format only, not against a running Home Assistant.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from signalweave_analytics import arrivals_by_day, local_time
from signalweave_events import format_ts

from .service import CoreService

DEVICE = {"identifiers": ["signalweave"], "name": "SignalWeave"}
PREFIX = "signalweave/v1/state"
SENSORS = {"arrivals_today": "Vehicle arrivals today", "vehicles_present": "Vehicles present",
           "silent_sensors": "Silent real sensors", "data_source": "Data source"}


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
    out = []
    for key, name in SENSORS.items():
        uid = f"signalweave_{key}"
        out.append((f"homeassistant/sensor/{uid}/config", json.dumps(
            {"name": name, "unique_id": uid, "state_topic": f"{PREFIX}/{key}", "device": DEVICE})))
        out.append((f"{PREFIX}/{key}", str(values[key])))
    latest: dict[str, dict] = {}
    for e in core.events("presence.enrolled_device", synthetic=False):
        latest[e["metadata"]["enrollment_ref"]] = e["metadata"]
    for ref, meta in latest.items():
        uid = f"signalweave_presence_{ref}"
        config_topic, state_topic = f"homeassistant/binary_sensor/{uid}/config", f"{PREFIX}/presence/{ref}"
        if meta.get("withdrawn"):  # an empty retained message removes the entity and its last state
            out += [(config_topic, ""), (state_topic, "")]
            continue
        out.append((config_topic, json.dumps(
            {"name": f"{ref} home", "unique_id": uid, "device_class": "presence",
             "state_topic": state_topic, "device": DEVICE})))
        out.append((state_topic, "ON" if meta["present"] else "OFF"))
    return out
