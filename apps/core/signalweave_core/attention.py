"""The "needs attention" list: what is wrong, derived from data core already stores.

Nothing here is a new event. A detector reads the latest sensor health, the supervisor's `node.status`, settings
commands and a few audit records, and names each problem with a cause from the closed list
`signalweave_events.privacy.ATTENTION_CAUSES`. The text an operator reads is one fixed sentence and one fix step per
cause (TEXT below); no error string, exception message or anything else a node wrote reaches the output.

A problem is raised only after it has lasted `raise_after_s[cause]`, and cleared only after it has been gone for
`clear_after_s`, so a flapping sensor is one issue. Flap rule (sensor health): reports that are bad (failed or
degraded) form one episode while the ok stretches between them are shorter than `flap_gap_s`; the issue is raised once
the bad time inside the episode adds up to `raise_after_s`, so a sensor that is bad 240 s in every 300 s is raised, one
short blip is not. A node that has been seen stays offline until it reports again, and a sensor that is
on the list stays there until it reports ok again: silence beyond `sensor_window_days` (which only decides which
sensors are looked at when none is listed yet; a sensor removed for good is ignored by an admin), or pruned
`node.status` or events, does not make it healthy. Raised issues are rows of
`attention_issues`, which is what makes an issue id stable across polls and restarts. While a node is offline one
`node_offline` item stands for everything else on that node; once it reports again the item is hidden at once and does
not suppress or count anything. Ignoring an issue (admin) is stored too, and ends when its time is up or its cause
clears.

Judgement, not measurement: the default times and the backlog limit below are choices, not tuned values.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import ATTENTION_CAUSES, ATTENTION_SEVERITIES, conforming, redact
from signalweave_sdk import seconds_since

from .service import sort_key

DOC = "docs/DEPLOYMENT.md, section Needs attention"

# cause -> (severity, what is wrong, the one thing to do). Fixed text: it never includes a value from an event.
TEXT: dict[str, tuple[str, str, str]] = {
    "node_offline": ("error", "This node has stopped reporting.",
                     "Check that the node is powered and on the network, then that its edge service is running."),
    "node_conflict": ("error", "Two installs seem to be using this node name.",
                      "Give each install its own node id, as described in " + DOC + "."),
    "failed": ("error", "This sensor has failed and is not producing data.",
               "Restart the edge service on the node; if it fails again, see " + DOC + "."),
    "adapter_error": ("error", "This sensor's adapter reported an error.",
                      "Restart the edge service on the node; if it fails again, see " + DOC + "."),
    "device_missing": ("error", "The device this sensor needs cannot be found.",
                       "Check that the device is plugged in and shows up on the node, then restart the edge service."),
    "permission_denied": ("error", "This sensor is not allowed to open its device.",
                          "Give the edge service's user access to the device, as described in " + DOC + "."),
    "degraded": ("warning", "This sensor is failing some of its readings.",
                 "Wait a few minutes; if it stays, check its device and cabling."),
    "no_data": ("warning", "This sensor has gone quiet.",
                "Check that its device is connected and the edge service on the node is running."),
    "clock_suspect": ("warning", "This node's clock seems to be wrong, so core is holding back its events.",
                      "Set the node's clock (enable time synchronisation) and restart the edge service."),
    "delivery_backlog": ("warning", "This node is holding events that it cannot deliver.",
                         "Check the network between the node and the server, and that the broker is running."),
    "push_refused": ("warning", "This node did not accept the last settings change.",
                     "Check that remote settings are on for the node, as described in " + DOC + "."),
}
assert set(TEXT) == ATTENTION_CAUSES and {v[0] for v in TEXT.values()} <= ATTENTION_SEVERITIES

# exception class names that a sensor.health event can carry (never a message), by what they mean
PERMISSION_ERRORS = frozenset({"PermissionError"})
MISSING_ERRORS = frozenset({"FileNotFoundError", "NotADirectoryError", "NoSuchDeviceError", "DeviceNotFoundError"})
# severity order of the list
_ORDER = {"error": 0, "warning": 1}
IGNORE_HOURS = (1, 24, 168)


@dataclass(frozen=True)
class Thresholds:
    stale_after_s: float = 900.0  # silence that is "no data" or "node offline" (as sensor_status and node_status)
    clear_after_s: float = 600.0  # gone this long before an issue ends
    # lasting this long before it is raised; causes not listed are raised at once (they are already debounced:
    # a node is offline only after 15 minutes of silence, a sensor fails only after repeated failures)
    raise_after_s: dict[str, float] = field(default_factory=lambda: {
        "degraded": 300.0, "delivery_backlog": 300.0, "adapter_error": 60.0, "device_missing": 60.0,
        "permission_denied": 60.0, "failed": 60.0})
    backlog: int = 100  # events waiting in the node's spool
    sensor_window_days: int = 7  # a sensor with no health report for longer is gone, not broken
    clock_window_s: float = 7200.0  # how long a deferred future timestamp counts
    command_window_s: float = 86400.0  # how long a refused settings command counts
    flap_gap_s: float = 300.0  # an ok stretch shorter than this does not end a run of bad reports (flap rule)


@dataclass(frozen=True)
class Condition:
    node: str
    sensor: str  # "" for the node itself
    cause: str
    since: datetime
    bad_s: float | None = None  # bad time inside the episode, when that is not just now - since (flap rule)


def reference(core: Any, wall: datetime) -> datetime:
    """The time base of the list: wall-clock `wall`, unless the stored data runs over an hour ahead of it (simulated
    or lab data), when it is the newest stored timestamp. Raising, expiring and ignoring all use this one base."""
    latest = core.latest_ts()
    if latest and parse_ts(latest) > wall + timedelta(hours=1):
        return parse_ts(latest)
    return wall


def issue_id(node: str, sensor: str, cause: str) -> str:
    """Stable: the same node, sensor and cause always give the same id."""
    return hashlib.sha256("\0".join((node, sensor, cause)).encode()).hexdigest()[:16]


def _health_cause(state: str, error: str | None) -> str:
    if error in PERMISSION_ERRORS:
        return "permission_denied"
    if error in MISSING_ERRORS:
        return "device_missing"
    if error:
        return "adapter_error"
    return "failed" if state == "failed" else "degraded"


class Attention:
    def __init__(self, core: Any, thresholds: Thresholds | None = None):
        self.core = core
        self.db = core.db
        self.th = thresholds or Thresholds()

    # -- detection (read only) ---------------------------------------------------------------------------
    def _nodes(self) -> list[str]:
        """Every node id in the events, found by hopping along the primary key (not a scan of every event)."""
        rows = self.db.execute(
            "WITH RECURSIVE n(x) AS (SELECT MIN(node_id) FROM events UNION ALL "
            "SELECT (SELECT MIN(node_id) FROM events WHERE node_id > n.x) FROM n WHERE x IS NOT NULL) "
            "SELECT x FROM n WHERE x IS NOT NULL").fetchall()
        return [r[0] for r in rows]

    def _sensors(self, since: str) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for node, sensor in self.db.execute(
                "SELECT DISTINCT node_id, sensor_id FROM events WHERE event_type='sensor.health' AND ts>=? "
                "ORDER BY node_id, sensor_id", (since,)):
            out.setdefault(node, []).append(sensor)
        return out

    def _listed_sensors(self) -> dict[str, set[str]]:
        """Sensors with a stored issue. A sensor that failed or went quiet and has not reported since stays on the
        list however long ago that was, as a node does: an edge sends health only when the state changes, so a sensor
        that has been dead for a week has one old report and the window must not turn it into 'all clear'."""
        out: dict[str, set[str]] = {}
        for node, sensor in self.db.execute("SELECT node_id, sensor_id FROM attention_issues WHERE sensor_id!=''"):
            out.setdefault(node, set()).add(sensor)
        return out

    def _health_run(self, node: str, sensor: str, since: str) -> list[tuple[datetime, dict]]:
        """Newest first: this sensor's latest health reports."""
        rows = self.db.execute(
            "SELECT ts, body FROM events WHERE event_type='sensor.health' AND ts>=? AND node_id=? AND sensor_id=? "
            "ORDER BY ts DESC, event_id DESC LIMIT 50", (since, node, sensor)).fetchall()
        return [(parse_ts(ts), conforming("sensor.health", json.loads(body).get("metadata", {}))) for ts, body in rows]

    def _backlog_since(self, node: str, newest: datetime) -> datetime:
        """When the current run of reports with a backlog over the limit began (within the last 48 reports)."""
        since = newest
        for (body,) in self.db.execute(
                "SELECT body FROM events WHERE node_id=? AND sensor_id=? AND event_type='node.status' "
                "ORDER BY ts DESC, event_id DESC LIMIT 48", (node, f"{node}-supervisor")):
            e = json.loads(body)
            if (conforming("node.status", e.get("metadata", {}))["spool_backlog"] or 0) < self.th.backlog:
                break
            since = min(since, parse_ts(e["timestamp"]))
        return since

    def _clock_nodes(self, now: datetime) -> dict[str, datetime]:
        """Nodes whose events core recently deferred for a timestamp far ahead (core records it once an hour)."""
        out: dict[str, datetime] = {}
        for at, detail in self.core.db.execute(
                "SELECT at, detail FROM audit WHERE kind='defer.future_timestamp' ORDER BY id DESC LIMIT 200"):
            when = parse_ts(at)
            if seconds_since(now, when) <= self.th.clock_window_s:
                out.setdefault(json.loads(detail).get("node"), when)
        return out

    def _last_event(self, node: str) -> datetime | None:
        row = self.db.execute("SELECT MAX(ts) FROM events WHERE node_id=?", (node,)).fetchone()
        return parse_ts(row[0]) if row and row[0] else None

    def conditions(self, now: datetime, arrived_by: datetime | None = None) -> list[Condition]:
        th, core = self.th, self.core
        out: list[Condition] = []
        stale = timedelta(seconds=th.stale_after_s)
        window = format_ts(now - timedelta(days=th.sensor_window_days))
        sensors = self._sensors(sort_key(window))
        listed = self._listed_sensors()  # a sensor that is already on the list is not dropped by the window
        for node, names in listed.items():
            sensors[node] = sorted(set(sensors.get(node, [])) | names)
        clocks = self._clock_nodes(now)
        nodes = self._nodes()
        for node in nodes:
            report = core._current_report(node)
            meta = conforming("node.status", report.get("metadata", {})) if report else {}
            reported = parse_ts(report["timestamp"]) if report else None
            runs = {s: self._health_run(node, s, "" if s in listed.get(node, ()) else sort_key(window))
                    for s in sensors.get(node, [])}
            seen = [r[0][0] for r in runs.values() if r] + ([reported] if reported else [])
            last = max(seen) if seen else self._last_event(node)  # any event: the window and pruning must not hide it
            if last is not None and now - last > stale:
                out.append(Condition(node, "", "node_offline", last + stale))
            if reported and core.node_conflict(node, arrived_by or now):
                out.append(Condition(node, "", "node_conflict", reported))
            if redact(node)[:64] in clocks:
                out.append(Condition(node, "", "clock_suspect", clocks[redact(node)[:64]]))
            if reported and (meta.get("spool_backlog") or 0) >= th.backlog:
                out.append(Condition(node, "", "delivery_backlog", self._backlog_since(node, reported)))
            out += self._push_conditions(node, meta, now)
            for sensor, run in runs.items():
                if run:
                    out += self._sensor_conditions(node, sensor, run, now, stale)
                else:  # its health events were pruned: it has not reported ok since, so the item stands
                    out += self._carried(node, sensor)
        for node, first in self._gone_nodes(set(nodes)):  # every event of it was pruned: it has not reported since
            out.append(Condition(node, "", "node_offline", first))
        return out

    def _carried(self, node: str, sensor: str) -> list[Condition]:
        """The sensor items already raised (and not in a clear hold) for a sensor that has no stored health left."""
        return [Condition(node, sensor, cause, parse_ts(first)) for cause, first in self.db.execute(
            "SELECT cause, first_seen FROM attention_issues WHERE node_id=? AND sensor_id=? AND clear_since IS NULL",
            (node, sensor))]

    def _gone_nodes(self, present: set[str]) -> list[tuple[str, datetime]]:
        return [(n, parse_ts(f)) for n, f in self.db.execute(
            "SELECT node_id, first_seen FROM attention_issues WHERE cause='node_offline'") if n not in present]

    def _sensor_conditions(self, node: str, sensor: str, run: list, now: datetime, stale: timedelta):
        when, latest = run[0]
        state = latest["state"]
        if state in ("failed", "degraded"):
            cause = _health_cause(state, latest["error"])
            since, bad_s = self._episode(run, now)
            return [Condition(node, sensor, cause, since, bad_s)]
        if state != "disabled" and now - when > stale:  # a heartbeat, "ok" or "recovered", that stopped
            return [Condition(node, sensor, "no_data", when + stale)]
        return []

    def _episode(self, run: list, now: datetime) -> tuple[datetime, float]:
        """The flap rule. `run` is newest first and starts with a bad report. Walk back over it: a bad report counts
        for the time until the next report (or now); ok time is a gap, and a gap of `flap_gap_s` or more ends the
        episode. Returns when the episode began and how long it was bad."""
        since, bad_s, gap_s, until = run[0][0], 0.0, 0.0, now
        for ts, m in run:
            span = max(0.0, (until - ts).total_seconds())
            until = ts
            if m["state"] in ("failed", "degraded"):
                bad_s += span
                gap_s = 0.0
                since = ts
            else:
                gap_s += span
                if gap_s >= self.th.flap_gap_s:
                    break
        return since, bad_s

    def _push_conditions(self, node: str, meta: dict, now: datetime) -> list[Condition]:
        row = self.db.execute("SELECT state, issued FROM node_commands WHERE node_id=? AND state!='pending' "
                              "ORDER BY issued DESC, seq DESC LIMIT 1", (node,)).fetchone()
        if not row:
            return []
        state, issued = row[0], parse_ts(row[1])
        if seconds_since(now, issued) > self.th.command_window_s:
            return []
        if state == "rejected" or (state == "expired" and meta.get("remote_settings") is False):
            return [Condition(node, "", "push_refused", issued)]
        return []

    # -- state machine ---------------------------------------------------------------------------------
    def _plan(self, now: datetime, wanted: dict[str, Condition]) -> tuple[list, list, list, list, list]:
        """What to change so the stored issues match `wanted`: (raise, touch, reset, drop, expired)."""
        stored = {r[0]: r for r in self.db.execute(
            "SELECT issue_id, node_id, sensor_id, cause, first_seen, clear_since FROM attention_issues")}
        raise_, touch, reset, drop = [], [], [], []
        for iid, c in wanted.items():
            if iid in stored:
                if stored[iid][5] is not None:
                    reset.append(iid)  # it came back before the hold ran out: still the same issue
            elif (c.bad_s if c.bad_s is not None else seconds_since(now, min(c.since, now))) \
                    >= self.th.raise_after_s.get(c.cause, 0.0):
                raise_.append(c)
        for iid, row in stored.items():
            if iid in wanted:
                continue
            if row[5] is None:
                touch.append(iid)
            # not seconds_since: it answers inf for a clock step back, which would end the hold at once
            elif (now - parse_ts(row[5])).total_seconds() >= self.th.clear_after_s:
                drop.append(iid)
        expired = [r[0] for r in self.db.execute("SELECT issue_id FROM attention_ignored WHERE expires<=?",
                                                 (format_ts(now),))]
        return raise_, touch, reset, drop, expired

    def evaluate(self, now: datetime, arrived_by: datetime | None = None) -> None:
        """Move the stored issues to match the data at `now`. Writes only when something changes.

        Core's loop and an API request can both get here. The stored rows are read again once the write lock is
        held, so the one that loses the race finds the issue already raised and does not insert it twice."""
        wanted = {issue_id(c.node, c.sensor, c.cause): c for c in self.conditions(now, arrived_by)}
        if not any(self._plan(now, wanted)):
            return
        with self.db:
            self.core.storage.begin_write("attention")
            raise_, touch, reset, drop, expired = self._plan(now, wanted)
            for c in raise_:
                self.db.execute("INSERT INTO attention_issues VALUES (?,?,?,?,?,?,NULL)",
                                (issue_id(c.node, c.sensor, c.cause), c.node, c.sensor, c.cause,
                                 TEXT[c.cause][0], format_ts(min(c.since, now))))
            for iid in touch:
                self.db.execute("UPDATE attention_issues SET clear_since=? WHERE issue_id=?", (format_ts(now), iid))
            for iid in reset:
                self.db.execute("UPDATE attention_issues SET clear_since=NULL WHERE issue_id=?", (iid,))
            for iid in drop:
                self.db.execute("DELETE FROM attention_issues WHERE issue_id=?", (iid,))
                self.db.execute("DELETE FROM attention_ignored WHERE issue_id=?", (iid,))  # the cause cleared
            for iid in expired:
                self.db.execute("DELETE FROM attention_ignored WHERE issue_id=?", (iid,))

    # -- what the API returns ----------------------------------------------------------------------------
    def report(self, now: datetime, arrived_by: datetime | None = None) -> dict[str, Any]:
        self.evaluate(now, arrived_by)
        ignored = {r[0]: r[1:] for r in self.db.execute("SELECT issue_id, actor, expires FROM attention_ignored")}
        rows = self.db.execute("SELECT issue_id, node_id, sensor_id, cause, severity, first_seen FROM attention_issues "
                               "ORDER BY node_id, sensor_id, cause").fetchall()
        # only a node that is still silent stands for its sensors: a node_offline row in its clear hold means the node
        # reports again, so it neither hides the sensors' own items nor counts them as suppressed
        held = {r[0] for r in self.db.execute("SELECT issue_id FROM attention_issues WHERE clear_since IS NOT NULL")}
        offline = {r[1] for r in rows if r[3] == "node_offline" and r[0] not in held}
        by_node: dict[str, dict[str, Any]] = {}
        for iid, node, sensor, cause, severity, first in rows:
            if cause == "node_offline" and iid in held:
                continue
            group = by_node.setdefault(node, {"node": node, "suppressed": 0, "issues": []})
            if node in offline and cause != "node_offline":
                group["suppressed"] += 1
                continue
            _, text, fix = TEXT[cause]
            group["issues"].append({
                "id": iid, "node": node, "sensor": sensor or None, "cause": cause, "severity": severity,
                "first_seen": first, "text": text, "fix": fix, "ignored": iid in ignored,
                "ignored_until": ignored[iid][1] if iid in ignored else None})
        groups = []
        for group in by_node.values():
            group["issues"].sort(key=lambda i: (_ORDER[i["severity"]], i["sensor"] or "", i["cause"]))
            groups.append(group)
        groups.sort(key=lambda g: (min((_ORDER[i["severity"]] for i in g["issues"] if not i["ignored"]), default=2),
                                   g["node"]))
        shown = [i for g in groups for i in g["issues"]]
        active = [i for i in shown if not i["ignored"]]
        return {"status": "attention" if active else "clear", "generated": format_ts(now),
                "counts": {"error": sum(i["severity"] == "error" for i in active),
                           "warning": sum(i["severity"] == "warning" for i in active),
                           "ignored": len(shown) - len(active),
                           "suppressed": sum(g["suppressed"] for g in groups)},
                "nodes_seen": len({r[1] for r in rows if r[3] == "node_offline"} | set(self._nodes())),
                "nodes": groups}

    # -- ignore (admin) ---------------------------------------------------------------------------------
    def _raised(self, iid: str) -> tuple | None:
        return self.db.execute("SELECT node_id, sensor_id, cause FROM attention_issues WHERE issue_id=?",
                               (iid,)).fetchone()

    def ignore(self, iid: str, hours: int, now: datetime, actor: str, wall: datetime | None = None) -> datetime:
        """Stop showing an issue for `hours` hours or until its cause clears. KeyError: no such issue now.
        `now` is the list's time base (`reference`), used to store and to expire the ignore; the audit record is
        stamped `wall` (default `now`)."""
        if hours not in IGNORE_HOURS:
            raise ValueError("hours must be one of " + ", ".join(map(str, IGNORE_HOURS)))
        row = self._raised(iid)
        if row is None:
            raise KeyError(iid)
        until = now + timedelta(hours=hours)
        with self.db:
            self.core.storage.begin_write("attention")
            self.db.execute("DELETE FROM attention_ignored WHERE issue_id=?", (iid,))
            self.db.execute("INSERT INTO attention_ignored VALUES (?,?,?,?)",
                            (iid, actor, format_ts(now), format_ts(until)))
        self.core.audit(wall or now, "attention.ignored", {"by": actor, "node": redact(row[0])[:64],
                                                   "sensor": row[1] or None, "cause": row[2], "hours": hours})
        return until

    def unignore(self, iid: str, now: datetime, actor: str) -> bool:
        """`now` stamps the audit record: the wall clock."""
        row = self._raised(iid)
        if row is None:
            raise KeyError(iid)
        with self.db:
            self.core.storage.begin_write("attention")
            removed = self.db.execute("DELETE FROM attention_ignored WHERE issue_id=?", (iid,)).rowcount
        if removed:
            self.core.audit(now, "attention.unignored", {"by": actor, "node": redact(row[0])[:64],
                                                         "sensor": row[1] or None, "cause": row[2]})
        return bool(removed)
