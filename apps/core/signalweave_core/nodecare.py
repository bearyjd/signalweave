"""Two read-only views for looking after a node (ADR-0024): a 24-hour strip per sensor and "what can I see" for a
silent node. Both use only what core has stored, on core's receipt clock, never a node's event timestamp. Nothing here
writes, and the only text is fixed here."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import conforming, redact

from .attention import Attention

CELL_MIN = 15
CELLS = 96
STATES = ("ok", "degraded", "failed", "disabled", "silent", "unknown")
_WORSE = {"unknown": 0, "ok": 1, "disabled": 2, "degraded": 3, "failed": 4}


def _cell_of(at: str, start: datetime) -> int:
    return int((parse_ts(at + "Z") - start) // timedelta(minutes=CELL_MIN))


def _state(body: str) -> str:
    state = conforming("sensor.health", json.loads(body).get("metadata", {})).get("state")
    return "ok" if state == "recovered" else state if state in _WORSE else "unknown"


def timeline(core: Any, now: datetime) -> dict[str, Any]:
    """96 cells of 15 minutes ending with the one `now` is in. An edge sends health only when the state changes, so a
    cell shows the last state reported (the worst of those in it) while core heard anything from the node, and
    "silent" when it heard nothing. A backlog delivered late counts when it arrived."""
    step = timedelta(minutes=CELL_MIN)
    aligned = now.replace(minute=now.minute - now.minute % CELL_MIN, second=0, microsecond=0)
    start = aligned - step * (CELLS - 1)
    mark, top = format_ts(start)[:19], format_ts(now)[:19]
    db = core.db
    heard: dict[str, set[int]] = {}  # node -> cells core received anything from it in
    for node, minute in db.execute(
            "SELECT DISTINCT node_id, substr(received_at, 1, 16) FROM events WHERE substr(received_at, 1, 19) >= ? "
            "AND substr(received_at, 1, 19) <= ?", (mark, top)):
        heard.setdefault(node, set()).add(_cell_of(minute + ":00", start))
    reports: dict[tuple[str, str], dict[int, list[str]]] = {}
    for node, sensor, at, body in db.execute(
            "SELECT node_id, sensor_id, substr(received_at, 1, 19), body FROM events WHERE event_type='sensor.health' "
            "AND substr(received_at, 1, 19) >= ? AND substr(received_at, 1, 19) <= ? ORDER BY rowid", (mark, top)):
        reports.setdefault((node, sensor), {}).setdefault(_cell_of(at, start), []).append(_state(body))
    sensors = []
    for key, info in core.sensor_status(now).items():
        node, sensor = info["node_id"], key.rsplit("/", 1)[-1]
        before = db.execute(
            "SELECT body FROM events WHERE event_type='sensor.health' AND node_id=? AND sensor_id=? AND "
            "substr(received_at, 1, 19) < ? ORDER BY rowid DESC LIMIT 1", (node, sensor, mark)).fetchone()
        current = _state(before[0]) if before else "unknown"
        cells = []
        for i in range(CELLS):
            new = reports.get((node, sensor), {}).get(i, [])
            shown = max([current, *new], key=_WORSE.__getitem__) if new else current
            current = new[-1] if new else current
            cells.append(shown if i in heard.get(node, ()) else "silent")
        sensors.append({"node_id": node, "sensor_id": sensor, "synthetic": info["synthetic"], "cells": cells})
    sensors.sort(key=lambda s: (s["node_id"], s["sensor_id"]))
    return {"start": format_ts(start), "cell_minutes": CELL_MIN, "sensors": sensors}


def _ago(now: datetime, then: datetime) -> str:
    minutes = int((now - then).total_seconds() // 60)
    if minutes < 0:
        return "at a time ahead of core's clock"
    if minutes < 120:
        return f"{minutes} minute{'' if minutes == 1 else 's'} ago"
    return f"{minutes // 60} hours ago" if minutes < 2880 else f"{minutes // 1440} days ago"


# audit kinds that name a node, with the fixed sentence for each. Core writes at most one of each per node per 5
# minutes to an hour, so they say "at least once", never a count.
_REFUSALS = {
    "defer.future_timestamp": "Core put off events stamped too far ahead: check the node's clock.",
    "defer.rate_limit": "Core put off messages that came faster than the set rate.",
    "reject.node_mismatch": "Core refused a message from this node that claimed another node's id.",
    "reject.consent_ended": "Core refused events from a sensor whose consent has ended.",
}


def diagnostic(core: Any, node: str, now: datetime, wall: datetime) -> dict[str, Any]:
    """What core has on record about one node, as fixed lines. KeyError: it has nothing."""
    db = core.db
    last = db.execute("SELECT received_at FROM events WHERE rowid=(SELECT MAX(rowid) FROM events WHERE node_id=?)",
                      (node,)).fetchone()
    name = redact(node)[:64]
    since = format_ts(wall - timedelta(hours=24))
    seen: dict[str, str] = {}
    for kind, at, detail in db.execute(
            f"SELECT kind, at, detail FROM audit WHERE kind IN ({','.join('?' * len(_REFUSALS))}) "
            "ORDER BY id DESC LIMIT 500", tuple(_REFUSALS)):
        d = json.loads(detail)
        if at >= since and kind not in seen and name in (d.get("node"), d.get("source")):
            seen[kind] = at
    if not last and not seen:
        raise KeyError(node)
    lines: list[tuple[str, str]] = []
    if last:
        at = parse_ts(last[0])
        lines.append(("last_message", f"Last message stored from this node: {last[0][:19]}Z, {_ago(now, at)}."))
    else:
        lines.append(("never_stored", "No message from this node has been stored."))
    report = core._current_report(node)
    if report:
        meta = conforming("node.status", report.get("metadata", {}))
        lines.append(("last_status", f"Its last status report arrived {_ago(now, core._heard(node, report))}."))
        if meta.get("spool_backlog"):
            lines.append(("backlog", f"At that report it held {int(meta['spool_backlog'])} events not yet delivered."))
        if meta.get("remote_settings") is False:
            lines.append(("pushes_off", "At that report it had settings pushes switched off."))
        if meta.get("restarts_recent"):
            lines.append(("restarts", f"At that report it had restarted {int(meta['restarts_recent'])} times "
                                      "in a short while."))
    else:
        lines.append(("no_status", "No status report from it is stored."))
    for kind, at in seen.items():
        lines.append((kind.replace(".", "_"), f"{_REFUSALS[kind]} Latest record: {at[:19]}Z."))
    (waiting,) = db.execute(
        "SELECT COUNT(*) FROM node_commands WHERE node_id=? AND state='pending'", (node,)).fetchone()
    if waiting:
        lines.append(("pending_commands", f"{waiting} settings change(s) are waiting for this node to answer."))
    if core.node_conflict(node, wall):
        lines.append(("conflict", "Two installs seem to be using this node id."))
    if any(m["node"] == node for m in Attention(core).maintenance(now)):
        lines.append(("maintenance", "It, or one of its sensors, is in maintenance."))
    lines.append(("limit", "Core cannot see the node or the network. If nothing arrives, check the node's power, "
                           "its network and the broker."))
    return {"node": node, "lines": [{"code": c, "text": t} for c, t in lines]}
