"""Saved alert rules, what they match now, and what they matched (ADR-0027).

A rule covers either system problems (the needs-attention list) at a level, or activity: one registered event type,
in a zone or anywhere, on chosen weekdays and hours of the site. It holds only members of fixed lists, numbers and
the name of a zone that a sensor reports. There is no name, note or other free text, and nothing in it can point at a
person or a vehicle.

Nothing is stored about a match. `current` (what the open dashboard polls) and `past` (the history) apply the rules
as they are now to the events, the attention list and the audit log as they are now, so a match is gone when its
event is.

Times. An event matches by its OWN time, read on a clock in the site's time zone. "22:00 to 06:00" means that clock
reads 22:00 or later, or earlier than 06:00, whatever the clocks did that night: an hour that comes twice counts
twice and one that is skipped never matches. The part after midnight belongs to the weekday the range began on.
Which matches are NEW is decided by core's receipt clock, so an event that arrives late still raises a banner, if it
happened in the last `LATE_H` hours. A receipt ahead of now (core's clock was set back) is not new.
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import EVENT_TYPES, ZONE, redact

from .attention import without_node_times
from .problems import past_problems, readable_from
from .service import CoreService, sort_key
from .storagewatch import current_issues

KEY = "alert_rules"  # row of `settings`: {"rules": [...], "quiet": [start, end] or null}
MAX_RULES = 20
# kinds that say something happened. The others are measurements and reports sent all the time: each would match.
ACTIVITY_TYPES = tuple(sorted(t for t in EVENT_TYPES if t.startswith(("vision.", "contact.", "presence."))))
COOLDOWNS = (5, 15, 30, 60, 240, 1440)  # minutes
LEVELS = ("error", "all")
SOURCES = ("all", "real", "simulated")
SYSTEM_KEYS = frozenset({"kind", "level", "cooldown", "enabled"})
ACTIVITY_KEYS = frozenset({"kind", "type", "zone", "days", "start", "end", "source", "cooldown", "enabled"})
LATE_H = 24
ZONES_DAYS = 7  # what a sensor last said of its zones counts for this long, or as long as short-term data is kept
REPORT_LAG = timedelta(hours=2)  # a camera reports its zones every hour: this long without one, it has none
ZONE_REPORTS = ("sensor.zones", "sensor.adapter")
KEYS = 20  # matches named to the dashboard, so that it can tell a new one
ENTRIES = 200  # groups in one answer of the history
AHEAD = timedelta(minutes=1)
WAITED = timedelta(minutes=5)  # a report stamped this far ahead of its receipt may have been put off until core took it


class TooManyRules(Exception):
    """The number of rules is limited."""


def _minute(value: Any) -> bool:
    return type(value) is int and 0 <= value < 1440


def check(rule: Any, zones: Iterable[str]) -> dict[str, Any]:
    """The rule, or ValueError with a fixed text that never repeats the input. `zones`: the names it may use."""
    kind = rule.get("kind") if isinstance(rule, dict) else None
    keys = SYSTEM_KEYS if kind == "system" else ACTIVITY_KEYS if kind == "activity" else None
    if keys is None:
        raise ValueError("kind must be system or activity")
    if set(rule) != keys:
        raise ValueError("a rule of this kind has exactly these fields: " + ", ".join(sorted(keys)))
    if type(rule["cooldown"]) is not int or rule["cooldown"] not in COOLDOWNS:
        raise ValueError("cooldown must be one of " + ", ".join(map(str, COOLDOWNS)))
    if type(rule["enabled"]) is not bool:
        raise ValueError("enabled must be true or false")
    if kind == "system":
        if not isinstance(rule["level"], str) or rule["level"] not in LEVELS:
            raise ValueError("level must be error or all")
        return dict(rule)
    if not isinstance(rule["type"], str) or rule["type"] not in ACTIVITY_TYPES:
        raise ValueError("type is not a kind of activity")
    if not isinstance(rule["source"], str) or rule["source"] not in SOURCES:
        raise ValueError("source must be all, real or simulated")
    days = rule["days"]
    if (not isinstance(days, list) or not 1 <= len(days) <= 7 or len({type(d) for d in days} | {int}) != 1
            or not all(0 <= d <= 6 for d in days) or len(set(days)) != len(days)):
        raise ValueError("days must be different numbers from 0 (Monday) to 6 (Sunday)")
    if not _minute(rule["start"]) or not _minute(rule["end"]):
        raise ValueError("start and end must be minutes of the day, from 0 to 1439")
    zone = rule["zone"]
    if zone is not None and (not isinstance(zone, str) or not ZONE.fullmatch(zone) or redact(zone) != zone
                             or zone not in zones):
        raise ValueError("no sensor reports a zone of that name")
    return {**rule, "days": sorted(days)}


def check_quiet(value: Any) -> list[int] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"start", "end"} or not _minute(value["start"]) \
            or not _minute(value["end"]) or value["start"] == value["end"]:
        raise ValueError("quiet must be null, or start and end as two different minutes of the day (0 to 1439)")
    return [value["start"], value["end"]]


def in_range(minute: int, start: int, end: int) -> bool:
    """`start` is inside and `end` is not. The same minute twice is a whole day."""
    return start <= minute < end if start < end else minute >= start or minute < end


def in_hours(rule: dict[str, Any], weekday: int, minute: int) -> bool:
    start, end = rule["start"], rule["end"]
    if not in_range(minute, start, end):
        return False
    began = weekday if start < end or minute >= start else (weekday - 1) % 7
    return began in rule["days"]


def site_clock(tz: ZoneInfo) -> Callable[[str], tuple[int, int]]:
    """Stored event time -> (weekday, minute of the day) on a clock in `tz`. Remembers each minute it is asked for."""
    known: dict[str, tuple[int, int]] = {}

    def read(ts: str) -> tuple[int, int]:
        got = known.get(ts[:16])
        if got is None:
            at = datetime.fromisoformat(ts[:16]).replace(tzinfo=timezone.utc).astimezone(tz)
            got = known[ts[:16]] = at.weekday(), at.hour * 60 + at.minute
        return got
    return read


class _Event:
    __slots__ = ("ts", "row", "id", "node", "sensor", "type", "zone", "synthetic", "received")

    def __init__(self, row: tuple):
        (self.ts, self.row, self.id, self.node, self.sensor, self.type, self.zone, self.synthetic,
         self.received) = row


class _Report:
    """The events that say which zones one sensor watched at one time: one for the sensor, one for each zone."""
    __slots__ = ("zones", "first", "last", "received")

    def __init__(self) -> None:
        self.zones: set[str] = set()
        self.first = self.last = 0  # arrival numbers (`rowid`)
        self.received = ""  # receipt of the last

    def add(self, zone: str | None, row: int, received: str) -> None:
        if zone is not None:
            self.zones.add(zone)
        self.first = min(self.first or row, row)
        if row > self.last:
            self.last, self.received = row, received


def _newest(by_time: dict[str, _Report]) -> dict[str, _Report]:
    """The reports that may be the newest: each one that no other follows both by the edge's clock and by arrival. The
    clock may have been set, and reports may arrive late, so neither decides alone. One stamped well ahead of its
    receipt was perhaps put off by core and may be older than all that arrived before it."""
    out: dict[str, _Report] = {}
    after = 0  # the latest first arrival of the reports with a later stamp
    for ts in sorted(by_time, reverse=True):
        report = by_time[ts]
        if report.last > after:
            out[ts] = report
        if parse_ts(ts) - parse_ts(report.received) <= WAITED:
            after = max(after, report.first)
    return out


def _agreed(reports: Iterable[_Report]) -> set[str]:
    return set.intersection(*(r.zones for r in reports))


class AlertRules:
    def __init__(self, core: CoreService):
        self.core, self.db = core, core.db

    # -- the stored rules ------------------------------------------------------------------------------
    def load(self) -> dict[str, Any]:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (KEY,)).fetchone()
        return json.loads(row[0]) if row else {"rules": [], "quiet": None}

    def _change(self, now: datetime, change: Callable[[dict], tuple[str, dict] | None]) -> None:
        """Read, change and write under one lock, with the audit record in the same commit. `change` edits the state
        and names the record; None leaves everything as it was."""
        with self.db:
            self.core.storage.begin_write("audit")
            state = self.load()
            record = change(state)
            if record:
                self.db.execute(self.core.storage.upsert_setting_sql, (KEY, json.dumps(state, sort_keys=True)))
                self.core._audit_row(now, *record)

    def save(self, given: Any, now: datetime, wall: datetime, actor: str, rule_id: str | None = None) -> dict[str, Any]:
        """Add a rule, or replace `rule_id`. ValueError: not a rule; KeyError: no such rule; TooManyRules."""
        zones = {zone for _, zone in self.zones_in_use(now)}
        saved: dict[str, Any] = {}

        def change(state: dict) -> tuple[str, dict] | None:
            rules = state["rules"]
            at = next((i for i, r in enumerate(rules) if r["id"] == rule_id), None)
            if rule_id is not None and at is None:
                raise KeyError(rule_id)
            # a rule may keep a zone that is gone since, so that it can still be switched off
            kept = {rules[at].get("zone")} if at is not None else set()
            rule = check(given, zones | kept)
            if at is None and len(rules) >= MAX_RULES:
                raise TooManyRules
            # not a running number: a gap in those would tell a viewer that there is a rule they cannot see
            saved.update(rule, id=rule_id or secrets.token_hex(8))
            if at is None:
                rules.append(saved)
            elif rules[at] == saved:
                return None
            else:
                rules[at] = saved
            return "alert.rule_added" if at is None else "alert.rule_changed", {"by": actor, **saved}

        self._change(wall, change)
        return saved

    def remove(self, rule_id: str, wall: datetime, actor: str) -> None:
        def change(state: dict) -> tuple[str, dict]:
            left = [r for r in state["rules"] if r["id"] != rule_id]
            if len(left) == len(state["rules"]):
                raise KeyError(rule_id)
            state["rules"] = left
            return "alert.rule_removed", {"by": actor, "id": rule_id}

        self._change(wall, change)

    def set_quiet(self, value: Any, wall: datetime, actor: str) -> None:
        quiet = check_quiet(value)

        def change(state: dict) -> tuple[str, dict] | None:
            if state["quiet"] == quiet:
                return None
            state["quiet"] = quiet
            return "alert.quiet_changed", {"by": actor, "quiet": quiet}

        self._change(wall, change)

    # -- zones -----------------------------------------------------------------------------------------
    def _reports(self, start: datetime) -> dict[tuple[str, str], dict[str, _Report]]:
        """What each (node, sensor) said of its zones from `start` on, by the time the edge stamped it with. A camera
        with every zone masked sends no zone report at all, only its hourly `sensor.adapter`, which is sent with the
        zones and carries the same time."""
        out: dict[tuple[str, str], dict[str, _Report]] = {}
        for node, sensor, zone, ts, row, received in self.db.execute(
                "SELECT node_id, sensor_id, CASE WHEN event_type='sensor.zones' THEN zone END, ts, rowid, received_at "
                "FROM events WHERE event_type IN ('sensor.zones', 'sensor.adapter') AND ts>=?",
                (sort_key(format_ts(start)),)):
            out.setdefault((node, sensor), {}).setdefault(ts, _Report()).add(zone, row, received)
        return out

    def _seen_zones(self, start: datetime, reports: dict) -> set[tuple[str, str, str]]:
        """(node, sensor, zone) of the sensors that have no zones to report (a door contact), by their events, and only
        where a zone report from before the event would still be stored. What a camera saw never counts: once its last
        reports have expired it would bring a masked zone back."""
        others = [t for t in ACTIVITY_TYPES if not t.startswith("vision.")]
        marks = ", ".join("?" * len(others))
        zoned = {key for key, by_time in reports.items() if any(r.zones for r in by_time.values())}
        return {(node, sensor, zone) for node, sensor, zone in self.db.execute(
            f"SELECT DISTINCT node_id, sensor_id, zone FROM events WHERE event_type IN ({marks}) AND ts>=? "
            "AND zone IS NOT NULL", (*others, sort_key(format_ts(start + REPORT_LAG)))).fetchall()
            if (node, sensor) not in zoned}

    def _zones_from(self, now: datetime) -> datetime:
        return now - timedelta(days=min(ZONES_DAYS, self.core.retention.days["short"]))

    def _reporting(self, node: str, sensor: str, newest: str) -> bool:
        """Whether nothing of the sensor is stamped so long after its `newest` report that another was due."""
        (last,) = self.db.execute("SELECT MAX(ts) FROM events WHERE node_id=? AND sensor_id=?",
                                  (node, sensor)).fetchone()
        return bool(last) and parse_ts(last) - parse_ts(newest) <= REPORT_LAG

    def zones_in_use(self, now: datetime) -> set[tuple[str, str]]:
        """(node, zone) that a sensor watches now, for operators. The server is never told which zones are masked, only
        what a camera reports, so a zone that is missing from its newest report (by the edge's clock) is treated as
        masked: it may have been masked, renamed or removed. A camera that is offline keeps the zones it had."""
        start = self._zones_from(now)
        reports = self._reports(start)
        out = {(node, zone) for node, _, zone in self._seen_zones(start, reports)}
        for (node, sensor), by_time in reports.items():
            newest = max(by_time)
            if self._reporting(node, sensor, newest):
                out |= {(node, zone) for zone in by_time[newest].zones}
        return out

    def zones_shown(self, now: datetime) -> set[tuple[str, str, str]]:
        """(node, sensor, zone) whose events a viewer may know of: stricter than `zones_in_use`, because a masked zone
        must not come back when the edge's clock was set, or when what it had kept arrives late. A zone counts only if
        every report that may be the camera's newest names it, and not if there may have been a newer one that is
        deleted or expired. Nothing of a forgotten node is shown."""
        start = self._zones_from(now)
        reports = self._reports(start)
        out, deleted = self._seen_zones(start, reports), self._deleted(start) if reports else []
        for (node, sensor), by_time in reports.items():
            newest = _newest(by_time)
            zones = _agreed(newest.values())
            if zones and self._reporting(node, sensor, max(by_time)):
                # the same by core's clock; and what came last is not from where reports have expired
                ts, received = self.db.execute("SELECT ts, received_at FROM events WHERE node_id=? AND sensor_id=? "
                                               "ORDER BY rowid DESC LIMIT 1", (node, sensor)).fetchone()
                stamp, latest = max(newest.items(), key=lambda r: r[1].last)
                if parse_ts(received) - parse_ts(latest.received) <= REPORT_LAG \
                        and ts >= sort_key(format_ts(start + REPORT_LAG)) \
                        and not any(stamp < until and (stamp < at or latest.received[:19] <= at[:19])
                                    for at, until, _ in deleted):
                    out |= {(node, sensor, zone) for zone in zones}
        forgotten = self.core.forgotten_nodes()
        return {z for z in out if z[0] not in forgotten}

    def _deleted(self, start: datetime) -> list[tuple[str, str, bool]]:
        """(when, up to which event time, whether of simulated events only) of the deletions from `start` on that may
        have taken a zone report. The record names a type only if it is a whole one."""
        found = [(at, json.loads(detail)) for at, detail in self.db.execute(
            "SELECT at, detail FROM audit WHERE kind='data.deleted' AND at>=?", (format_ts(start)[:19],))]
        return [(sort_key(at), sort_key(d["until"]), "simulated_only" in d) for at, d in found
                if d["removed"] and (isinstance(d["prefix"], bool) or d["prefix"] in ZONE_REPORTS)]

    def zones_described(self, now: datetime) -> dict[tuple[str, str], tuple[list[dict], bool]]:
        """What each camera says of its zones, for the operators' map and editor: (its zone events, whether that is what
        it has now). A push replaces all zones of a camera, so it may only start from a set that is certain: the reports
        that may be the newest (as in `zones_shown`) agree in every zone and shape, none may have been deleted after
        them, and they are not old ones that have only just come. If it is not certain, the events are all that any of
        them names, each as in the one with the latest stamp. One silent for `REPORT_LAG` by both clocks has none."""
        start, since = self._zones_from(now), now - REPORT_LAG
        reports, out = self._reports(start), {}
        deleted = self._deleted(start) if reports else []
        for (node, sensor), by_time in reports.items():
            newest = _newest(by_time)
            sets: list[dict[str, dict]] = []  # by stamp, the latest last
            simulated = False
            for ts in sorted(newest):
                sets.append({})
                for body, synthetic in self.db.execute(
                        "SELECT body, synthetic FROM events WHERE node_id=? AND sensor_id=? AND ts=? "
                        "AND event_type IN ('sensor.zones', 'sensor.adapter') ORDER BY rowid", (node, sensor, ts)):
                    event, simulated = json.loads(body), bool(synthetic)
                    if event["event_type"] == "sensor.zones" and event["zone"]:
                        sets[-1][event["zone"]] = event
            shapes = [{zone: e["metadata"]["polygon"] for zone, e in zones.items()} for zones in sets]
            stamp, latest = max(newest.items(), key=lambda r: r[1].last)
            recent = parse_ts(max(newest)) >= since
            came = any(parse_ts(r.received) >= since for r in newest.values())
            certain = (all(s == shapes[0] for s in shapes) and (recent or not came)
                       and not any(stamp < until and (stamp < at or latest.received[:19] <= at[:19])
                                   and (simulated or not only) for at, until, only in deleted))
            events = {zone: e for zones in sets for zone, e in zones.items()} if recent or came else {}
            out[node, sensor] = list(events.values()), certain
        return out

    def _zones(self, now: datetime, viewer: bool) -> tuple[set[tuple[str, str, str]] | None, set[str]]:
        """(what `_matching` may match, None for all; the names of the zones that are reported)"""
        if not viewer:
            return None, {zone for _, zone in self.zones_in_use(now)}
        shown = self.zones_shown(now)
        return shown, {zone for *_, zone in shown}

    # -- matching --------------------------------------------------------------------------------------
    def _events(self, rules: list[dict], since: datetime, received: str = "") -> list[_Event]:
        """Events of the types the rules name, from `since` on, oldest first; `received`: that arrived since then."""
        types = sorted({r["type"] for r in rules if r["kind"] == "activity"})
        if not types:
            return []
        marks = ", ".join("?" * len(types))
        sql = ("SELECT ts, rowid, event_id, node_id, sensor_id, event_type, zone, synthetic, received_at FROM events "
               f"WHERE event_type IN ({marks}) AND ts>=?")
        args = [*types, sort_key(format_ts(since))]
        if received:
            sql += " AND substr(received_at, 1, 19)>=?"
            args.append(received)
        return [_Event(r) for r in self.db.execute(sql + " ORDER BY ts, rowid", args)]

    @staticmethod
    def _matching(rule: dict, events: list[_Event], clock: Callable, zones: set | None) -> list[_Event]:
        """`zones`: only events in one of these (a viewer), None for all."""
        return [e for e in events if e.type == rule["type"]
                and (rule["zone"] is None or e.zone == rule["zone"])
                and (rule["source"] == "all" or bool(e.synthetic) == (rule["source"] == "simulated"))
                and (zones is None or e.zone is None or (e.node, e.sensor, e.zone) in zones)
                and in_hours(rule, *clock(e.ts))]

    def _shown(self, state: dict, names: set[str], viewer: bool, hidden: tuple[str, ...]) -> list[dict]:
        """The rules this user may know of. A viewer is not told of one about an operator-only type, nor of one about
        a zone that is not in `names` (see `_zones`)."""
        out = []
        for rule in state["rules"]:
            known = rule["kind"] == "system" or rule["zone"] is None or rule["zone"] in names
            if viewer and (not known or rule.get("type", "").startswith(hidden)):
                continue
            out.append({**rule, "zone_reported": known} if rule["kind"] == "activity" else rule)
        return out

    def _simulated(self, issue: dict[str, Any], held: dict) -> bool:
        """Whether an issue is about simulated data: the newest event of its sensor, or of every sensor of its node."""
        node, sensor = issue["node"], issue["sensor"]
        if (node, sensor) not in held:
            pairs = [(node, sensor)] if sensor else [
                (n, s) for n, s in self.core._sensors() if n == node and s != f"{n}-supervisor"]
            newest = [self.db.execute("SELECT synthetic FROM events WHERE node_id=? AND sensor_id=? ORDER BY ts DESC "
                                      "LIMIT 1", pair).fetchone() for pair in pairs]
            held[node, sensor] = bool(newest) and all(n and n[0] for n in newest)
        return held[node, sensor]

    def _issues(self, now: datetime, viewer: bool) -> list[dict[str, Any]]:
        held: dict = {}
        groups = current_issues(self.core, now)
        return [{**i, "simulated": self._simulated(i, held)} for g in (without_node_times(groups) if viewer else groups)
                for i in g["issues"]]

    @staticmethod
    def _covers(rule: dict, severity: str) -> bool:
        return rule["level"] == "all" or severity == "error"

    @staticmethod
    def quiet_at(state: dict, minute: int) -> bool:
        return state["quiet"] is not None and in_range(minute, *state["quiet"])

    def current(self, now: datetime, tz: ZoneInfo, *, viewer: bool, hidden: tuple[str, ...]) -> dict[str, Any]:
        """The rules, and for each that matches: how much arrived within its cooldown (activity) or stands now (system).
        When to show a banner is up to the page, which knows what it has shown."""
        state = self.load()
        quiet = state["quiet"] and {"start": state["quiet"][0], "end": state["quiet"][1]}
        out: dict[str, Any] = {"timezone": str(tz), "generated": format_ts(now), "quiet": quiet, "quiet_now": False,
                               "rules": [], "alerts": []}
        local = now.astimezone(tz)
        out["quiet_now"] = self.quiet_at(state, local.hour * 60 + local.minute)
        if not state["rules"]:
            return out
        activity = any(r["kind"] == "activity" for r in state["rules"])
        zones, names = self._zones(now, viewer) if activity else (None, set())
        out["rules"] = self._shown(state, names, viewer, hidden)
        rules = [r for r in out["rules"] if r["enabled"]]
        if not rules:
            return out

        def second(at: datetime) -> str:
            return format_ts(at)[:19]
        cutoff = {r["id"]: second(now - timedelta(minutes=r["cooldown"])) for r in rules}
        events = [e for e in self._events(rules, now - timedelta(hours=LATE_H), min(cutoff.values()))
                  if e.received[:19] <= second(now + AHEAD)]
        issues = self._issues(now, viewer) if any(r["kind"] == "system" for r in rules) else []
        clock = site_clock(tz)
        for rule in rules:
            if rule["kind"] == "system":
                standing = [i for i in issues if not i["ignored"] and self._covers(rule, i["severity"])]
                if standing:
                    nodes: dict[str | None, int] = {}
                    for i in standing:
                        nodes[i["node"]] = nodes.get(i["node"], 0) + 1
                    out["alerts"].append({
                        "rule": rule["id"], "count": len(standing), "simulated": sum(i["simulated"] for i in standing),
                        "latest": max((i["first_seen"] for i in standing if i["first_seen"]), key=parse_ts,
                                      default=None),
                        "nodes": [{"node": n, "count": c} for n, c in nodes.items()],
                        "keys": [i["id"] for i in standing][:KEYS]})
                continue
            found = [e for e in self._matching(rule, events, clock, zones)
                     if e.received[:19] >= cutoff[rule["id"]]]
            if found:
                out["alerts"].append({
                    "rule": rule["id"], "count": len(found), "simulated": sum(e.synthetic for e in found),
                    "latest": found[-1].ts, "zones": sorted({e.zone for e in found if e.zone}),
                    "keys": [e.id for e in sorted(found, key=lambda e: -e.row)[:KEYS]]})
        return out

    def past(self, since: datetime, now: datetime, tz: ZoneInfo, *, viewer: bool,
             hidden: tuple[str, ...]) -> dict[str, Any]:
        """What the rules that are switched on match in the events from `since` on, newest first. Matches of one rule
        that begin within its cooldown of the first are one entry. `problems_since`: from when on problems that are
        over could be read back, if that is not the whole time (null)."""
        state = self.load()
        zones, names = self._zones(now, viewer)
        rules = [r for r in self._shown(state, names, viewer, hidden) if r["enabled"]]
        clock, entries = site_clock(tz), []
        events = self._events(rules, since)
        for rule in rules:
            if rule["kind"] == "system":
                continue
            groups: list[list[_Event]] = []
            until = ""
            for e in self._matching(rule, events, clock, zones):
                if e.ts >= until:
                    groups.append([])
                    until = sort_key(format_ts(parse_ts(e.ts) + timedelta(minutes=rule["cooldown"])))
                groups[-1].append(e)
            for group in groups[-ENTRIES - 1:]:
                first = group[0]
                entries.append({
                    "rule": rule["id"], "first": first.ts, "last": group[-1].ts, "count": len(group),
                    "simulated": sum(e.synthetic for e in group), "zones": sorted({e.zone for e in group if e.zone}),
                    "late": parse_ts(first.received) - parse_ts(first.ts) > timedelta(minutes=15),
                    "quiet": self.quiet_at(state, clock(first.ts)[1])})
        problems_since = None
        if any(r["kind"] == "system" for r in rules):
            readable, _ = readable_from(self.core, since, now)
            problems_since = format_ts(readable) if readable > since else None
            issues = [{**i, "until": None} for i in self._issues(now, viewer)]
            problems = issues + past_problems(self.core, since, now, issues, viewer=viewer)
            for rule in rules:
                if rule["kind"] == "system":
                    entries += [{
                        "rule": rule["id"], "first": p["first_seen"], "last": p["until"], "count": 1,
                        "simulated": int(p["simulated"]), "node": p["node"], "sensor": p["sensor"], "text": p["text"],
                        "severity": p["severity"], "ignored": p["ignored"],
                        "quiet": bool(p["first_seen"]) and self.quiet_at(state, clock(p["first_seen"])[1])}
                        for p in problems if self._covers(rule, p["severity"])]
        # a problem that stands and whose beginning a viewer is not told comes first
        entries.sort(key=lambda e: sort_key(e["first"] or format_ts(now)), reverse=True)
        return {"timezone": str(tz), "since": format_ts(since), "problems_since": problems_since, "rules": rules,
                "entries": entries[:ENTRIES], "more": len(entries) > ENTRIES}
