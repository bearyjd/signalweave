"""Saved alert rules, what they match now, and what they matched (ADR-0027).

A rule covers either system problems (the needs-attention list) at a level, or activity: one registered event type,
in a zone or anywhere, on chosen weekdays and hours of the site. It holds only members of fixed lists, numbers and
the name of a zone that a sensor reports. There is no name, note or other free text, and nothing in it can point at a
person or a vehicle.

Nothing is stored about a match. `current` (what the open dashboard polls) and `past` (the history) apply the rules
as they are now to the events, the attention list and the audit log as they are now, so a match is gone when its
event is.

A viewer account that is limited to places (ADR-0041, experimental) gets the rules that are about its places, and
only what was seen or reported in them (`places` of `current` and `past`): nothing that names no zone, no rule about
system problems or enrolled devices. Alerts that are sent know no accounts.

Times. An event matches by its OWN time, read on a clock in the site's time zone. "22:00 to 06:00" means that clock
reads 22:00 or later, or earlier than 06:00, whatever the clocks did that night: an hour that comes twice counts
twice and one that is skipped never matches. The part after midnight belongs to the weekday the range began on.
Which matches are NEW is decided by core's receipt clock, so an event that arrives late still raises a banner, if it
happened in the last `LATE_H` hours. A receipt ahead of now (core's clock was set back) is not new.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import EVENT_TYPES, ZONE, redact

from .attention import Attention, without_node_times
from .cameras import LIVE, ZONES_DAYS, place_names
from .coverage import CROSSED, Scope, coverage
from .problems import past_problems, readable_from
from .service import CoreService, Places, sort_key
from .storagewatch import current_issues

DELIVERY_KEY, DELIVERY_STATE_KEY = "alert_delivery", "alert_delivery_state"  # rows of `settings`, see delivery.py
MAIL_KEY, MAIL_STATE_KEY = "alert_mail", "alert_mail_state"  # the same for mail, see maildelivery.py
KEY = "alert_rules"  # row of `settings`: {"rules": [...], "quiet": [start, end] or null}
MAX_RULES = 20
# kinds that say something happened. The others are measurements and reports sent all the time: each would match.
ACTIVITY_TYPES = tuple(sorted(t for t in EVENT_TYPES if t.startswith(("vision.", "contact.", "presence."))
                              and t != "presence.unrecognized"))  # never sent out by a rule (ADR-0048)
COOLDOWNS = (5, 15, 30, 60, 240, 1440)  # minutes
LEVELS = ("error", "all")
SOURCES = ("all", "real", "simulated")
SYSTEM_KEYS = frozenset({"kind", "level", "cooldown", "enabled"})
ACTIVITY_KEYS = frozenset({"kind", "type", "zone", "days", "start", "end", "source", "cooldown", "enabled"})
LATE_H = 24
QUIET_KEPT = timedelta(hours=4 * LATE_H + 1)  # see `_note_quiet`
# what counts in the places of a limited account (`service._in_zones`): the only kinds of rule it is told of
PLACE_TYPES = ("vision.", "contact.")
REPORT_LAG = timedelta(hours=2)  # a camera reports its zones every hour: this long without one, it has none
ZONE_REPORTS = ("sensor.zones", "sensor.lines", "sensor.adapter")
REPORTS = ", ".join(f"'{t}'" for t in ZONE_REPORTS)
KEYS = 20  # matches named to the dashboard, so that it can tell a new one
ENTRIES = 200  # groups in one answer of the history
AHEAD = timedelta(minutes=1)
NOW = timedelta(minutes=15)  # what `cameras_now` looks at
HELD = timedelta(hours=2)  # reports that say the same for this long are not all late ones: a current one comes hourly


class TooManyRules(Exception):
    """The number of rules is limited."""


def _minute(value: Any) -> bool:
    return type(value) is int and 0 <= value < 1440


def at_line(event_type: str) -> bool:
    return event_type.startswith("vision.") and event_type.endswith((".crossed_in", ".crossed_out"))


def check(rule: Any, zones: Iterable[str], lines: Iterable[str] = ()) -> dict[str, Any]:
    """The rule, or ValueError with a fixed text that never repeats the input. `zones`, `lines`: the names it may
    use."""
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
    zones, others = (lines, zones) if at_line(rule["type"]) else (zones, lines)
    if isinstance(zone, str) and zone in others and zone not in zones:  # such a rule would never match
        raise ValueError("a line goes with a kind that crosses it, and a zone with any other kind")
    if zone is not None and (not isinstance(zone, str) or not ZONE.fullmatch(zone) or redact(zone) != zone
                             or zone not in zones):
        raise ValueError("no sensor reports a line of that name" if at_line(rule["type"]) else
                         "no sensor reports a zone of that name")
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
    """The events that say which zones and lines one sensor watched at one time: one for the sensor, one for each zone
    and line (`zones` has the names of both)."""
    __slots__ = ("ts", "zones", "lines", "first", "last", "began", "received")

    def __init__(self, ts: str) -> None:
        self.ts = ts
        self.zones: set[str] = set()
        self.lines: set[str] = set()
        self.first = self.last = 0  # arrival numbers (`rowid`)
        self.began = self.received = ""  # receipt of the first and of the last

    def add(self, zone: str | None, line: bool, row: int, received: str) -> None:
        if zone is not None:
            self.zones.add(zone)
            if line:
                self.lines.add(zone)
        if not self.first or row < self.first:
            self.first, self.began = row, received
        if row > self.last:
            self.last, self.received = row, received


def _held(reports: list[_Report]) -> bool:
    """Whether these reports (all of a camera since some moment, by arrival) go on for `HELD`, by core's clock. The time
    between two counts for an hour at most, because a camera reports every hour and core's clock may be set, and it
    starts again where a report is missing."""
    held = timedelta()
    for a, b in zip(reports, reports[1:], strict=False):
        gap = parse_ts(b.began) - parse_ts(a.began)
        held = timedelta() if gap > REPORT_LAG else held + min(max(gap, timedelta()), timedelta(hours=1))
        if held >= HELD:
            return True
    return False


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
        zones, lines = self.names_in_use(now)
        saved: dict[str, Any] = {}

        def change(state: dict) -> tuple[str, dict] | None:
            rules = state["rules"]
            at = next((i for i, r in enumerate(rules) if r["id"] == rule_id), None)
            if rule_id is not None and at is None:
                raise KeyError(rule_id)
            # a rule may keep a zone that is gone since, so that it can still be switched off
            old = rules[at] if at is not None else {}
            kept = {old.get("zone")}
            rule = check(given, *((zones, lines | kept) if at_line(old.get("type", "")) else (zones | kept, lines)))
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
                self._restart_delivery(rule_id, wall)
            return "alert.rule_added" if at is None else "alert.rule_changed", {"by": actor, **saved}

        self._change(wall, change)
        return saved

    def remove(self, rule_id: str, wall: datetime, actor: str) -> None:
        def change(state: dict) -> tuple[str, dict]:
            left = [r for r in state["rules"] if r["id"] != rule_id]
            if len(left) == len(state["rules"]):
                raise KeyError(rule_id)
            state["rules"] = left
            self._forget_delivery(rule_id)
            return "alert.rule_removed", {"by": actor, "id": rule_id}

        self._change(wall, change)

    def problems_stored(self) -> dict[str, str]:
        """Every problem on core's list, also what is ignored, in maintenance or not shown for another reason: its id,
        and a key that tells it from an earlier or later one of the same kind."""
        return {i: hashlib.sha256(f"{i}\0{first}".encode()).hexdigest()[:16]
                for i, first in self.db.execute("SELECT issue_id, first_seen FROM attention_issues")}

    def delivery_start(self, wall: datetime) -> dict[str, Any]:
        """From when on a rule is sent, and which problems stood already."""
        return {"since": format_ts(wall), "stood": sorted(self.problems_stored().values())}

    def _restart_delivery(self, rule_id: str, wall: datetime) -> None:
        """A changed rule is sent for what comes from now on."""
        for key in (DELIVERY_KEY, MAIL_KEY):
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            held = json.loads(row[0]) if row else {}
            if rule_id in held.get("rules", ()):
                held["rules"][rule_id] = self.delivery_start(wall)
                self.db.execute(self.core.storage.upsert_setting_sql, (key, json.dumps(held, sort_keys=True)))

    def _forget_delivery(self, rule_id: str) -> None:
        """What delivery holds of a rule goes with the rule, in the same commit."""
        for key in (DELIVERY_KEY, DELIVERY_STATE_KEY, MAIL_KEY, MAIL_STATE_KEY):
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            held = json.loads(row[0]) if row else {}
            if rule_id in held.get("rules", ()):
                del held["rules"][rule_id]
                self.db.execute(self.core.storage.upsert_setting_sql, (key, json.dumps(held, sort_keys=True)))

    def _note_quiet(self, quiet: list[int] | None, wall: datetime) -> None:
        """What was in quiet hours is not sent because they are changed: delivery keeps which held until when, for as
        long as a message can look back: at what arrived in the 2 days before the last try without an answer, which
        can be a day and the longest pause ago (`_kept` in delivery.py), and happened up to `LATE_H` before.
        The latest 50 changes at the most."""
        for key in (DELIVERY_KEY, MAIL_KEY):
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if row is None:
                continue
            held = json.loads(row[0])
            kept = [s for s in held.get("quiet", []) if wall - parse_ts(s[0]) < QUIET_KEPT][-49:]
            held["quiet"] = [*kept, [format_ts(wall), quiet]]
            self.db.execute(self.core.storage.upsert_setting_sql, (key, json.dumps(held, sort_keys=True)))

    def set_quiet(self, value: Any, wall: datetime, actor: str) -> None:
        quiet = check_quiet(value)

        def change(state: dict) -> tuple[str, dict] | None:
            if state["quiet"] == quiet:
                return None
            self._note_quiet(state["quiet"], wall)
            state["quiet"] = quiet
            return "alert.quiet_changed", {"by": actor, "quiet": quiet}

        self._change(wall, change)

    # -- zones -----------------------------------------------------------------------------------------
    def _reports(self, start: datetime, *, arrived: bool = False) -> dict[tuple[str, str], dict[str, _Report]]:
        """What each (node, sensor) said of its zones from `start` on (by core's clock if `arrived`), by the time the
        edge stamped it with. A camera with every zone masked sends no zone report at all, only its hourly
        `sensor.adapter`, which is sent with the zones and carries the same time."""
        since, value = (("substr(received_at, 1, 19)", format_ts(start)[:19]) if arrived else
                        ("ts", sort_key(format_ts(start))))
        out: dict[tuple[str, str], dict[str, _Report]] = {}
        for node, sensor, zone, ts, row, received, kind in self.db.execute(
                "SELECT node_id, sensor_id, CASE WHEN event_type='sensor.adapter' THEN NULL ELSE zone END, ts, rowid, "
                f"received_at, event_type FROM events WHERE event_type IN ({REPORTS}) AND ts>='' AND {since}>=?",
                (value,)):
            by_time = out.setdefault((node, sensor), {})
            if ts not in by_time:
                by_time[ts] = _Report(ts)
            by_time[ts].add(zone, kind == "sensor.lines", row, received)
        return out

    def _seen_zones(self, start: datetime, reports: dict, hidden: str = "-") -> set[tuple[str, str, str]]:
        """(node, sensor, zone) of the sensors that have no zones to report (a door contact), by their events, and only
        where a zone report from before the event would still be stored. What a camera saw never counts: once its last
        reports have expired it would bring a masked zone back. Nor does a type that starts with `hidden`."""
        others = [t for t in ACTIVITY_TYPES if not t.startswith(("vision.", hidden))]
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
        masked: it may have been masked, renamed or removed. A camera that is offline keeps the zones it had. Lines
        are among them."""
        return {(node, zone) for node, zone, _ in self._in_use(now)}

    def names_in_use(self, now: datetime) -> tuple[set[str], set[str]]:
        """The names of the zones, and those of the lines, by the same rule."""
        used = self._in_use(now)
        return {name for _, name, line in used if not line}, {name for _, name, line in used if line}

    def _in_use(self, now: datetime) -> set[tuple[str, str, bool]]:
        start = self._zones_from(now)
        reports = self._reports(start)
        out = {(node, zone, False) for node, _, zone in self._seen_zones(start, reports)}
        for (node, sensor), by_time in reports.items():
            newest = max(by_time)
            if self._reporting(node, sensor, newest):
                out |= {(node, zone, zone in by_time[newest].lines) for zone in by_time[newest].zones}
        return out

    def zones_shown(self, now: datetime) -> set[tuple[str, str, str]]:
        """See `_zones_shown`."""
        with self.core.snapshot():  # a deletion between the reads would leave reports without the note on it
            return self._zones_shown(now)

    def _zones_shown(self, now: datetime) -> set[tuple[str, str, str]]:
        """(node, sensor, zone) whose events a viewer may know of: stricter than `zones_in_use`, because a masked zone
        must not come back when the edge's clock was set, or when what it had kept arrives late. Only the order in which
        core received the reports counts. After one that does not name the zone (or may not have: one that is gone) the
        zone is hidden until the reports have named it for `HELD`: an edge that delivers old reports for so long has
        delivered a current one too. Only a camera of which core has every report that ever came is shown at once.
        No event that a viewer is not told of has a part in it, or a zone that vanishes would tell of it. Nothing of a
        forgotten node is shown."""
        start = self._zones_from(now)
        reports = self._reports(start, arrived=True)  # before what is gone, or a deletion in between would go unseen
        out, gone = self._seen_zones(start, reports, "presence."), self.core.zone_reports_gone()
        for (node, sensor), by_time in reports.items():
            listed = sorted(by_time.values(), key=lambda r: r.last)
            if not listed[-1].zones or self._overdue(node, sensor, max(by_time), listed[-1].received):
                continue
            missing = gone(node, sensor)
            left = [r for r in listed if missing is None or r.first > missing]
            known = missing is not None or self._reported_before(node, sensor, listed[0].began)
            for zone in listed[-1].zones:
                lacking = max((r.last for r in left if zone not in r.zones), default=0)
                if not (lacking or known) or _held([r for r in left if r.first > lacking]):
                    out.add((node, sensor, zone))
        forgotten = self.core.forgotten_nodes()
        return {z for z in out if z[0] not in forgotten}

    def _overdue(self, node: str, sensor: str, newest: str, received: str) -> bool:
        """Whether a health report of the sensor shows, by either clock, that a report of its zones was due: it is
        stamped so long after the `newest` one, or came so long after the last was `received`."""
        due = sort_key(format_ts(parse_ts(newest) + REPORT_LAG))
        if self.db.execute("SELECT 1 FROM events WHERE node_id=? AND sensor_id=? AND event_type='sensor.health' "
                           "AND ts>? LIMIT 1", (node, sensor, due)).fetchone():
            return True
        last = self.db.execute("SELECT received_at FROM events WHERE node_id=? AND sensor_id=? AND "
                               "event_type='sensor.health' ORDER BY rowid DESC LIMIT 1", (node, sensor)).fetchone()
        return last is not None and parse_ts(last[0]) - parse_ts(received) > REPORT_LAG

    def _reported_before(self, node: str, sensor: str, began: str) -> bool:
        """Whether the sensor sent health reports long before the first report of its zones."""
        first = self.db.execute("SELECT received_at FROM events WHERE node_id=? AND sensor_id=? AND "
                                "event_type='sensor.health' ORDER BY rowid LIMIT 1", (node, sensor)).fetchone()
        return first is not None and parse_ts(began) - parse_ts(first[0]) > REPORT_LAG

    def _said(self, node: str, sensor: str, report: _Report) -> dict[tuple[str, str] | None, dict]:
        """The events of a report by type and name, as a zone and a line may have the same one; None: what those that
        say how many lines and how many zones there are say, as one."""
        rows = [json.loads(body) for (body,) in self.db.execute(
            f"SELECT body FROM events WHERE node_id=? AND sensor_id=? AND ts=? AND event_type IN ({REPORTS}) "
            "ORDER BY rowid", (node, sensor, report.ts))]
        out: dict = {(e["event_type"], e["zone"]): e for e in rows if e["event_type"] == "sensor.zones" and e["zone"]
               or e["event_type"] == "sensor.lines" and e["zone"]}
        if numbers := [e for e in rows if e["event_type"] == "sensor.lines" and not e["zone"]]:
            out[None] = {**numbers[-1], "metadata": {k: v for e in numbers for k, v in e["metadata"].items()}}
        return out

    def _all_here(self, node: str, sensor: str, listed: list[_Report]) -> bool:
        """Whether the last of these reports (by arrival) has as many lines and as many zones as it says. One that
        says no number of zones is from a node too old to say it, or broke off before it: the latter if the report
        before, or one that came within `REPORT_LAG` of it, said one. So the first report of a camera that says the
        number is taken for whole if it breaks off before that."""
        last = listed[-1]
        said = self._said(node, sensor, last)
        numbers = said[None]["metadata"] if None in said else {}
        here = Counter(key[0] for key in said if key)
        if any(here[kind] < (numbers.get(key) or 0)
               for kind, key in (("sensor.lines", "count"), ("sensor.zones", "zones"))):
            return False
        if "zones" in numbers:
            return True
        lag, came = REPORT_LAG, parse_ts(last.received)
        before = [r for i, r in enumerate(listed[:-1])
                  if i == len(listed) - 2 or came - parse_ts(r.received) <= lag]
        return not any("zones" in self._said(node, sensor, r).get(None, {}).get("metadata", {}) for r in before)

    def _fast(self, start: datetime) -> set[str]:
        """Nodes of which core has put off events stamped too far ahead. What they stamped then may come at any time."""
        return {json.loads(detail)["node"] for (detail,) in self.db.execute(
            "SELECT detail FROM audit WHERE kind='defer.future_timestamp' AND at>=?", (format_ts(start)[:19],))}

    def zones_described(self, now: datetime) -> dict[tuple[str, str], tuple[list[dict], bool]]:
        """See `_zones_described`."""
        with self.core.snapshot():  # a deletion between the reads would leave reports without the note on it
            return self._zones_described(now)

    def _zones_described(self, now: datetime) -> dict[tuple[str, str], tuple[list[dict], bool]]:
        """What each camera says of its zones and lines, for the operators' map and editor: (its zone and line events,
        whether that is what it has now). A push replaces all zones of a camera, so it may only start from a set that is
        certain. A report settles it if it came when it was made (it has the latest stamp, core received it within
        `LIVE` of that, and the node's clock has not been ahead) and all that came after it say the same, shapes
        included. Else they must have said the same for `HELD`. If it is not certain, the events are all that the
        reports of the last hours name, each as it came last. A report with fewer lines or zones than it says there
        are is never certain. A camera silent for `REPORT_LAG` by both clocks has none here, which does not say that
        it has none: see `heard_lately`."""
        start, since = self._zones_from(now), now - REPORT_LAG
        reports, out = self._reports(start, arrived=True), {}
        gone, fast = self.core.zone_reports_gone(), self._fast(start) if reports else set()
        for (node, sensor), by_time in reports.items():
            listed = sorted(by_time.values(), key=lambda r: r.last)
            last, newest = listed[-1], by_time[max(by_time)]
            zones, missing = self._said(node, sensor, last), gone(node, sensor) or 0

            def shapes(events: dict) -> dict:
                # "no lines" says no more than a node does that is too old to say it
                return {name: e["metadata"] if name else e["metadata"]["count"]
                        for name, e in events.items() if name or e["metadata"].get("count")}
            whole = self._all_here(node, sensor, listed)
            right = redact(node)[:64] not in fast and all(parse_ts(r.ts) - parse_ts(r.received) <= LIVE for r in listed)
            certain, same = False, []
            for r in reversed(listed):  # as far back as it takes, while they say the same as the last
                if not whole or r.first <= missing or shapes(self._said(node, sensor, r)) != shapes(zones):
                    break
                same.append(r)
                certain = (right and r is newest and parse_ts(r.received) - parse_ts(r.ts) <= LIVE) or _held(same[::-1])
                if certain:
                    break
            if self._silent(last, newest, since):
                zones = {}
            elif not certain:
                about = [r for r in listed if parse_ts(last.received) - parse_ts(r.received) <= HELD]
                zones = {key: e for r in ([newest] if newest not in about else []) + about
                         for key, e in self._said(node, sensor, r).items()}
            out[node, sensor] = [e for key, e in zones.items() if key], certain
        return out

    @staticmethod
    def _silent(last: _Report, newest: _Report, since: datetime) -> bool:
        return max(parse_ts(last.received), parse_ts(newest.ts)) < since

    def heard_lately(self, now: datetime) -> dict[tuple[str, str], tuple[datetime, bool]]:
        """Of each camera that said within `REPORT_LAG` which zones and lines it has: when it made its last report,
        and whether that is all here. It is not if it has fewer lines or zones than it says, or says no number of
        zones where one before it did (`_all_here`), and may not be if it names less than the one before and the node
        has sent nothing since. Of any other camera it is not known: it may have some, and none is shown."""
        out = {}
        for (node, sensor), by_time in self._reports(self._zones_from(now), arrived=True).items():
            listed = sorted(by_time.values(), key=lambda r: r.last)
            last = listed[-1]
            if self._silent(last, by_time[max(by_time)], now - REPORT_LAG):
                continue
            less = len(listed) > 1 and not (
                self._said(node, sensor, listed[-2]).keys() <= self._said(node, sensor, last).keys())
            whole = self._all_here(node, sensor, listed) and (not less or self.db.execute(
                "SELECT 1 FROM events WHERE node_id=? AND rowid>? LIMIT 1", (node, last.last)).fetchone() is not None)
            # by the node's clock, by which it judges whether a command ran out; not later than it came, because a
            # clock that was ahead may have been put back since
            out[node, sensor] = min(parse_ts(last.ts), parse_ts(last.received)), whole
        return out

    def lines_offered(self, now: datetime) -> set[tuple[str, str]]:
        """(node, sensor) of the cameras that can count at lines: they say how many they have, 0 too. A node that is
        too old says nothing of them, nor does a camera that only sees motion."""
        said = {}
        for key, by_time in self._reports(self._zones_from(now), arrived=True).items():
            last = max(by_time.values(), key=lambda r: r.last)
            numbers = self._said(*key, last).get(None)
            said[key] = bool(numbers) and "count" in numbers["metadata"]
        return {key for key, yes in said.items() if yes}

    def _zones(self, now: datetime, viewer: bool,
               places: Places | None = None) -> tuple[set[tuple[str, str, str]] | Places | None, set[str]]:
        """(what `_matching` may match, None for all; the names of the zones that are reported). `places`: those of a
        limited account, as `zones_shown` allowed them; nothing else decides then."""
        if places is not None:
            return places, {zone for *_, zone in places}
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
        """`zones`: only events in one of these, None for all. What names no zone passes a viewer's zones, but not the
        `Places` of a limited account."""
        unzoned = not isinstance(zones, Places)
        return [e for e in events if e.type == rule["type"]
                and (rule["zone"] is None or e.zone == rule["zone"])
                and (rule["source"] == "all" or bool(e.synthetic) == (rule["source"] == "simulated"))
                and (zones is None or e.zone is None and unzoned or (e.node, e.sensor, e.zone) in zones)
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

    def _of_places(self, state: dict, places: Places) -> list[dict]:
        """The rules that a limited account may know of: about what cameras and contacts report, anywhere or at a
        place that it is shown. A name counts only as what the place is, a camera's line, a camera's zone or a
        contact: else a rule about another sensor would show, by a name that one of these places has as something
        else, and no camera or contact of the account could be watching for it."""
        reported = place_names(self.core)  # what no camera reported is a contact (`_seen_zones`)
        cameras = {(reported[place], place[2]) for place in places if place in reported}
        contacts = {place[2] for place in places if place not in reported}

        def theirs(rule: dict) -> bool:
            if rule["zone"] is None:
                return True
            if rule["type"].startswith("contact."):
                return rule["zone"] in contacts
            return (at_line(rule["type"]), rule["zone"]) in cameras
        return [{**rule, "zone_reported": True} for rule in state["rules"]
                if rule["kind"] == "activity" and rule["type"].startswith(PLACE_TYPES) and theirs(rule)]

    def _simulated(self, issue: dict[str, Any], held: dict, viewer: bool) -> bool:
        """Whether an issue is about simulated data: the newest event of its sensor, or of every sensor of its node. For
        a viewer the newest report of its health, which is no sign of an event that is hidden."""
        only = " AND event_type='sensor.health'" if viewer else ""
        node, sensor = issue["node"], issue["sensor"]
        if (node, sensor) not in held:
            pairs = [(node, sensor)] if sensor else [
                (n, s) for n, s in self.core._sensors() if n == node and s != f"{n}-supervisor"]
            newest = [self.db.execute("SELECT synthetic FROM events WHERE node_id=? AND sensor_id=?" + only +
                                      " ORDER BY ts DESC LIMIT 1", pair).fetchone() for pair in pairs]
            if viewer:  # a sensor that has no health report left says nothing
                newest = [n for n in newest if n]
            held[node, sensor] = bool(newest) and all(n and n[0] for n in newest)
        return held[node, sensor]

    def _issues(self, now: datetime, viewer: bool, *, stored: bool = False) -> list[dict[str, Any]]:
        """`stored`: the list as core last stored it, for a caller that only reads."""
        held: dict = {}
        groups = Attention(self.core).current(now, evaluate=False) if stored else current_issues(self.core, now)
        return [{**i, "simulated": self._simulated(i, held, viewer)}
                for g in (without_node_times(groups) if viewer else groups) for i in g["issues"]]

    @staticmethod
    def _covers(rule: dict, severity: str) -> bool:
        return rule["level"] == "all" or severity == "error"

    @staticmethod
    def quiet_at(state: dict, minute: int) -> bool:
        return state["quiet"] is not None and in_range(minute, *state["quiet"])

    @staticmethod
    def scopes(rules: list[dict], zones: Iterable[tuple[str, str, str]] | None, *, others: bool = True,
               hours: ZoneInfo | None = None) -> list[Scope]:
        """What these rules about activity need to have been watched. Rules of another source, zone or kind need other
        sensors, so they are not put together: a real camera would stand for a simulated one."""
        types: dict[tuple[str, str | None, str, bool], set[str]] = {}
        for r in rules:
            # nor one for a line with one for a zone: they may have one name
            types.setdefault((r["source"], r["zone"], r["type"].split(".")[0], r["type"] in CROSSED), set()).add(
                r["type"])
        return [Scope(tuple(sorted(those)), others=others, zone=zone,
                      synthetic={"all": None, "real": False, "simulated": True}[source],
                      viewer_zones=zones if zones is None or isinstance(zones, Places) else tuple(sorted(zones)),
                      hours=hours)
                for (source, zone, *_), those in types.items()]

    def cameras_now(self, now: datetime, *scopes: Scope) -> str | None:
        """Whether the cameras of all of these are watched now: watched, not_watched or unknown."""
        return coverage(self.core, now - NOW, now, now, *scopes).state_now

    def changes_in(self, now: datetime, minutes: int, *scopes: Scope) -> list[str]:
        """What kinds of change to these cameras fall in the last `minutes`. For a viewer's scope only that a camera
        came or went."""
        found = coverage(self.core, now - timedelta(minutes=minutes), now, now, *scopes)
        return sorted({c["what"] for c in found.changes})

    def current(self, now: datetime, tz: ZoneInfo, *, viewer: bool, hidden: tuple[str, ...],
                cameras_now: Callable[..., str | None] | None = None,
                places: Callable[[], Places] | None = None,
                changes_in: Callable[..., list[str]] | None = None) -> dict[str, Any]:
        """The rules, and for each that matches: how much arrived within its cooldown (activity) or stands now (system).
        When to show a banner is up to the page, which knows what it has shown. `cameras_now`, only if a rule waits for
        something that cameras see: whether they are watched now, in one word (ADR-0029). A caller that asks often can
        give a `cameras_now` that keeps the word for a while, and the same for `changes_in`: an alert of something that
        cameras see has `changes` if the cameras or their setup changed within its cooldown. `places`: for a limited
        account, what gives the places for `_zones`; called only if there is a rule it could be told of."""
        state = self.load()
        quiet = state["quiet"] and {"start": state["quiet"][0], "end": state["quiet"][1]}
        out: dict[str, Any] = {"timezone": str(tz), "generated": format_ts(now), "quiet": quiet, "quiet_now": False,
                               "rules": [], "alerts": []}
        local = now.astimezone(tz)
        out["quiet_now"] = self.quiet_at(state, local.hour * 60 + local.minute)
        if not state["rules"]:
            return out
        activity = [r for r in state["rules"] if r["kind"] == "activity"]
        if places is None:
            zones, names = self._zones(now, viewer) if activity else (None, set())
            out["rules"] = self._shown(state, names, viewer, hidden)
        elif any(r["type"].startswith(PLACE_TYPES) for r in activity):
            zones, _ = self._zones(now, viewer, places())
            out["rules"] = self._of_places(state, zones)
        rules = [r for r in out["rules"] if r["enabled"]]
        if not rules:
            return out

        if seen := [r for r in rules if r.get("type", "").startswith("vision.")]:
            scopes = self.scopes(seen, zones, others=False)
            word = cameras_now(*scopes) if cameras_now else self.cameras_now(now, *scopes)
            out["cameras_now"] = word or ("watched" if places is None else "unknown")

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
                if rule["type"].startswith("vision."):
                    asked = (now, rule["cooldown"], *self.scopes([rule], zones, others=False))
                    if changed := (changes_in or self.changes_in)(*asked):
                        out["alerts"][-1]["changes"] = changed
        return out

    def unsent(self, rules: list[dict], since: dict[str, datetime], until: datetime, now: datetime,
               tz: ZoneInfo) -> dict[str, list]:
        """For delivery (ADR-0028), which holds the snapshot: by rule id what a viewer may see of the events that
        arrived from `since` to `until`, or of the problems that stand, ignored ones included."""
        shown, _ = self._zones(now, True) if any(r["kind"] == "activity" for r in rules) else (None, set())
        issues = self._issues(now, True, stored=True) if any(r["kind"] == "system" for r in rules) else []
        first, last, clock = min(since.values()), sort_key(format_ts(until)), site_clock(tz)
        events = [e for e in self._events(rules, first - timedelta(hours=LATE_H), format_ts(first)[:19])
                  if sort_key(e.received) < last]
        out: dict[str, list] = {}
        for rule in rules:
            if rule["kind"] == "system":
                out[rule["id"]] = [i for i in issues if self._covers(rule, i["severity"])]
            else:
                begun = sort_key(format_ts(since[rule["id"]]))
                out[rule["id"]] = [e for e in self._matching(rule, events, clock, shown)
                                   if sort_key(e.received) >= begun]
        return out

    def past(self, since: datetime, now: datetime, tz: ZoneInfo, *, viewer: bool,
             hidden: tuple[str, ...], places: Callable[[], Places] | None = None) -> dict[str, Any]:
        """What the rules that are switched on match in the events from `since` on, newest first. Matches of one rule
        that begin within its cooldown of the first are one entry. `problems_since`: from when on problems that are
        over could be read back, if that is not the whole time (null). `coverage`, only if there is a rule about
        activity: what was watched of the time by the sensors these rules need (ADR-0029). `places`: for a limited
        account, see `_zones`."""
        clock, entries, seen = site_clock(tz), [], {}
        with self.core.snapshot():
            state = self.load()
            zones, names = self._zones(now, viewer, None if places is None else places())
            listed = (self._shown(state, names, viewer, hidden) if places is None else
                      self._of_places(state, zones))
            rules = [r for r in listed if r["enabled"]]
            events = self._events(rules, since)
            if activity := [r for r in rules if r["kind"] == "activity"]:
                seen["coverage"] = coverage(
                    self.core, since, now, now, *self.scopes(activity, zones, hours=tz if viewer else None)).as_json()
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
                "entries": entries[:ENTRIES], "more": len(entries) > ENTRIES, **seen}
