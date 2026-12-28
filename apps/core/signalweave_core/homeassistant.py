"""Optional Home Assistant MQTT discovery: a few aggregate states, nothing event-level.

Format per https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery. Tried with Home Assistant 2026.12.3 by
tests/homeassistant_smoke.py.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from signalweave_analytics import arrivals_by_day, baseline_drift, local_midnight, local_time
from signalweave_events import format_ts

from .advisories import cert_items, disk_warn_bytes, drift_item, standing
from .alertrules import NOW
from .arrivals import COUNTED, arrivals
from .attention import Attention
from .attention import reference as attention_reference
from .coverage import Scope, coverage
from .service import CoreService
from .storagewatch import attention

DEVICE = {"identifiers": ["signalweave"], "name": "SignalWeave"}
PREFIX = "signalweave/v1/state"
SENSORS = {"arrivals_today": "Vehicle arrivals today", "vehicles_present": "Vehicles present",
           "silent_sensors": "Silent real sensors", "data_source": "Data source",
           "arrivals_coverage": "Cameras watched today"}
EXPIRE_S = 600  # core publishes every minute: after this long without, Home Assistant shows no old value
# How long the broker keeps a state (it is retained). Home Assistant counts EXPIRE_S from when it receives a value, so
# after a restart of its own it would show one from days ago as new, and that for 10 minutes. Three missed rounds.
KEPT_S = 180
# in `settings`: the labels whose presence entity the broker may hold. Both of its messages are kept without end, so one
# whose events are deleted (Forget, Delete, retention) must still be removed, which needs its label until that is done
PUBLISHED_KEY = "ha_presence_published"
NOT_KNOWN = "None"  # what Home Assistant's MQTT sensor takes for the state "unknown"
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
        a = arrivals(core, now - timedelta(days=120), now, tz, False)
        value = baseline_drift(a.daily, a.skip, today=now.astimezone(tz).date())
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


def kept_s(topic: str) -> int | None:
    """How long the broker may keep a message, or None for always: discovery, and presence, which has no
    `expire_after` either: who was at home last is shown until core says something else."""
    return KEPT_S if topic.startswith(f"{PREFIX}/") and not topic.startswith(f"{PREFIX}/presence/") else None


def presence_topics(ref: str) -> tuple[str, str]:
    """(discovery, state) of the presence entity of one label."""
    return f"homeassistant/binary_sensor/signalweave_presence_{ref}/config", f"{PREFIX}/presence/{ref}"


def _published(core: CoreService) -> set[str]:
    row = core.db.execute("SELECT value FROM settings WHERE key=?", (PUBLISHED_KEY,)).fetchone()
    return set(json.loads(row[0])) if row else set()


def _note_published(core: CoreService, refs: set[str]) -> None:
    with core.db:
        core.db.execute(core.storage.upsert_setting_sql, (PUBLISHED_KEY, json.dumps(sorted(refs))))


def removed(core: CoreService, topics: set[str]) -> None:
    """The broker has these removals: forget the labels of which it has both."""
    held = _published(core)
    done = {ref for ref in held if topics.issuperset(presence_topics(ref))}
    if done:
        _note_published(core, held - done)


def messages(core: CoreService, now: datetime, tz: ZoneInfo) -> list[tuple[str, str]]:
    """Retained (topic, payload) pairs: discovery configs followed by current states."""
    today = now.astimezone(tz).date()
    with core.snapshot():  # so that the count and what was watched are of one state
        evs = core.events(prefix="vision.vehicle.", since=format_ts(now - timedelta(days=2)),
                          synthetic=False)  # simulated visits must not drive automations
        watched = coverage(core, local_midnight(today, tz), now, now, Scope(COUNTED, synthetic=False)).times
        present = core.vehicles_present(now, synthetic=False)
        watching = coverage(core, now - NOW, now, now, Scope(COUNTED, synthetic=False)).state_now
    arrived = arrivals_by_day([e for e in evs if local_time(e, tz).date() == today], tz).get(today.isoformat(), 0)
    values = {
        "arrivals_today": arrived if arrived or watched.some else NOT_KNOWN,  # nobody watched: a 0 would be a claim
        "arrivals_coverage": watched.state,
        # a camera that does not watch now is no reason to say 0 (a fault that is over does not count)
        "vehicles_present": present if present or watching == "watched" else NOT_KNOWN,
        # simulated sensors are not real ones that went quiet
        "silent_sensors": sum(s["stale"] for s in core.sensor_status(now).values() if not s["synthetic"]),
        "data_source": data_source(core, now),
    }
    ref = attention_reference(core, now)
    report, fault = attention(core, ref)
    beside = standing(core, report, Attention(core).silent_nodes(), fault, ref, disk_warn_bytes(os.environ))
    values |= {"attention_errors": report["counts"]["error"], "attention_warnings": report["counts"]["warning"],
               "in_maintenance": report["counts"]["maintenance"],
               "restart_loops": sum(a["cause"] == "restart_loop" for a in beside)}
    values["advisories"] = len(beside) + len(drift_item(drift_for(core, now, tz))) + len(cert_items(os.environ, now))
    out = []
    for key, name in {**SENSORS, **ATTENTION_SENSORS}.items():
        uid = f"signalweave_{key}"
        out.append((f"homeassistant/sensor/{uid}/config", json.dumps(
            {"name": name, "unique_id": uid, "state_topic": f"{PREFIX}/{key}", "expire_after": EXPIRE_S,
             "device": DEVICE})))
        out.append((f"{PREFIX}/{key}", str(values[key])))
    uid = f"signalweave_{ATTENTION_PROBLEM}"
    out.append((f"homeassistant/binary_sensor/{uid}/config", json.dumps(
        {"name": "Needs attention", "unique_id": uid, "device_class": "problem", "expire_after": EXPIRE_S,
         "state_topic": f"{PREFIX}/{ATTENTION_PROBLEM}", "device": DEVICE})))
    # an advisory is on the dashboard's "Worth a look" list: this signal is on while anything there or above it stands
    problem = values["attention_errors"] or values["attention_warnings"] or values["advisories"]
    out.append((f"{PREFIX}/{ATTENTION_PROBLEM}", "ON" if problem else "OFF"))
    latest: dict[str, dict] = {}
    newest: dict[str, dict] = {}  # from any node: a withdrawal is not undone by forgetting the node that sent it
    forgotten = core.forgotten_nodes()
    for e in core.events("presence.enrolled_device", synthetic=False):
        newest[e["metadata"]["enrollment_ref"]] = e["metadata"]
        if e["node_id"] not in forgotten:
            latest[e["metadata"]["enrollment_ref"]] = e["metadata"]
    held = _published(core)
    shown = set()
    for ref in sorted(newest.keys() | held):
        meta = None if newest.get(ref, {}).get("withdrawn") else latest.get(ref)
        uid = f"signalweave_presence_{ref}"
        config_topic, state_topic = presence_topics(ref)
        # an empty retained message removes the entity and its last state: a device whose newest report from any node
        # is a withdrawal, one that only forgotten nodes reported (not current; back when a node reports it again), or
        # one that was published and has no stored event any more
        if meta is None or meta.get("withdrawn"):
            out += [(config_topic, ""), (state_topic, "")]
            continue
        out.append((config_topic, json.dumps(
            {"name": f"{ref} home", "unique_id": uid, "device_class": "presence",
             "state_topic": state_topic, "device": DEVICE})))
        out.append((state_topic, "ON" if meta["present"] else "OFF"))
        shown.add(ref)
    if not shown <= held:
        _note_published(core, held | shown)  # before it is sent: a crash in between must not lose the label
    return out
