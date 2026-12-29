"""Was anybody watching? The one answer for every count (ADR-0029).

`coverage` says for a period and a set of cameras in which time they were watched, in which not, and in which that is
not known, with the reason. It is worked out from what is stored each time, so a late backlog, a deletion or an expiry
needs no correction. What the health reports say comes from `spans.replay`. Laid over that is what core knows besides:
which cameras there were and what they could see (`cameras.py`), and which data is gone or was refused.

Every rule for viewers is applied here, so that no caller can forget one. Nothing in a viewer's answer depends on which
zones a camera named earlier, on an event of a zone that is not shown, or on what a node says of itself.
"""
from __future__ import annotations

import json
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Hashable, Iterable, Sequence
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone, tzinfo
from functools import cache, cached_property
from typing import Any, NamedTuple

from signalweave_analytics.digest import hour_floor
from signalweave_analytics.metrics import crossing_of
from signalweave_analytics.spans import (
    GAP,
    NOT_WATCHED,
    NOTED,
    REACHES,
    RULE,
    SPEAKS,
    UNKNOWN,
    Report,
    SiteStretch,
    Spans,
    Stretch,
    Times,
    ViewReport,
    combine,
    combine_totals,
    joined,
    lay_over,
    left_out,
    noted,
    over,
    replay,
    unwatched,
)
from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import EVENT_TYPES, conforming, redact

from . import cameras, storagewatch
from .cameras import LIVE, OPERATING, named
from .service import DEFAULT_RETENTION, RETENTION_CAP, CoreService, Places, _in_zones, _without, sort_key

Key = tuple[str, str]  # (node, sensor), as the audit log names them
Place = tuple[str, str, str]  # (node, sensor, zone or line)
Span = tuple[datetime, datetime]
FIRST, LAST = (at.replace(tzinfo=timezone.utc) for at in (datetime.min, datetime.max))
DAY = timedelta(days=1)
SWAPPED = "swapped"  # beside the words of `sensor.view`: from here on another camera speaks
BEGUN = "begun"  # and here it was started
MOVED_AGO = timedelta(days=7)  # so long before a view was taken as right the camera may have been moved
DUE = timedelta(hours=1)  # a sensor describes itself this often
STRONG = ("expired", "deleted", "refused", "clock")  # these come before every other reason
FOR_VIEWERS = ("failed", "off", "restarted", "silent", "not_heard", "expired", "motion_only", "no_camera", "not_shown",
               "place_not_shown")
# what the figures count: vehicles, and the visits to each zone. A passage at a line is none (see `counts`)
COUNTED = ("vision.vehicle.", "vision.person.", "vision.animal.", "vision.package.")
CROSSED = tuple(t for t in sorted(EVENT_TYPES) if crossing_of(t))
SEEN_AT = {"line": CROSSED, "zone": tuple(t for t in sorted(EVENT_TYPES) if t.startswith(COUNTED) and t not in CROSSED)}
VEHICLE = ("vision.vehicle.entered", "vision.vehicle.exited")
# what only a detector tells. Motion needs none
DETECTED = ("vision.vehicle", "vision.person", "vision.animal", "vision.package")
OTHER_KINDS = tuple(t for t in sorted(EVENT_TYPES) if t.startswith(("vision.person.", "vision.animal.",
                                                                    "vision.package.")))
# what a list of all events holds, without what a node says of its settings, which nobody counts
LISTED = ("audit.", "contact.", "gps.", "sensor.health", "vision.", "weather.")
SOON_GONE = ("presence.", "rf.", "wireless.")  # the same, of which some is kept for days only
# The types of a list that is not limited to some. What is kept for days limits only the time of the sensors that send
# such events, so that a radio changes nothing in a list of what a camera sent.
EVERYTHING = LISTED + SOON_GONE
# what the adapters of this repository send, by the name with which they describe themselves
ADAPTERS = {"camera": "vision", "sim-vision": "vision", "spectrum": "rf", "sim-sdr": "rf", "gpsd": "gps",
            "sim-gps": "gps", "sim-weather": "weather", "presence": "presence"}
IN_PLACES = ("contact.", "vision.")  # what counts in `Places`: see `service._in_zones`


def counts(types: tuple[str, ...], kind: str) -> bool:
    """Whether a figure made of these types, or prefixes of them, has this one in it. Those of `COUNTED` stand for
    visits: a passage at a line (ADR-0038) is in a figure only by its own name, or by a wider prefix."""
    return kind.startswith(tuple(t for t in types if t not in COUNTED) if crossing_of(kind) else types)


def _what(types: tuple[str, ...]) -> str | None:
    """What a name means in a figure made of these types: a zone, a line, or either."""
    if types and all(map(crossing_of, types)):
        return "line"
    return None if any(counts(types, t) for t in CROSSED) else "zone"


@dataclass(frozen=True)
class Scope:
    """What a figure is made of."""
    types: tuple[str, ...]  # event types, or prefixes of them, that are counted; or `EVERYTHING`
    sensors: tuple[Key, ...] | None = None  # (node, sensor), such as radios; None: the cameras
    others: bool = False  # with `sensors` None, for a list of events: whatever sends such events, not only cameras
    node: str | None = None  # of those only the ones of this node
    sensor: str | None = None  # and with this name
    zone: str | None = None  # or line: by the types (`_what`). None, with passages only: the cameras that have a line
    synthetic: bool | None = None  # only simulated, only real, or both
    # as `allowed()` has them; None: operator or admin. `Places`: only the sensors of those are there
    viewer_zones: tuple[tuple[str, str, str], ...] | Places | None = None
    hours: tzinfo | None = None  # what is said of a camera's view only by whole hours of this zone (a viewer: always)
    any_kind: bool = False  # a camera that can tell people, animals or packages watches, also if it can tell no vehicle
    known: bool = False  # with `others`: not the sensors of which nothing tells whether they send what is counted


class Note(NamedTuple):
    """That the view of these cameras was not as it should be, in time that was watched (ADR-0035)."""
    start: datetime
    end: datetime
    what: str
    sensors: tuple[Key, ...]


class Gap(NamedTuple):
    start: datetime
    end: datetime
    state: str
    reason: str
    sensors: tuple[Key, ...]  # those that share it; none if no camera is on the list for that time


# -- stretches ----------------------------------------------------------------------------------------
def _within(stretches: Iterable[Stretch], spans: Spans) -> list[Stretch]:
    return [s._replace(start=a, end=b) for s in stretches for a, b in spans.clipped(s.start, s.end) if a < b]


def _rest(*spans: Spans) -> Spans:
    """All time that none of these covers."""
    out, at = [], FIRST
    for a, b in Spans(s for one in spans for s in one.spans).spans:
        if at < a:
            out.append((at, a))
        at = max(at, b)
    return Spans([*out, (at, LAST)] if at < LAST else out)


def _say(stretches: list[Stretch], spans: Spans, state: str, reason: str,
         instead_of: Callable[[str | None], bool]) -> list[Stretch]:
    """`lay_over` only where the reason so far may be replaced."""
    under = [s for s in stretches if instead_of(s.reason)]
    return sorted([s for s in stretches if not instead_of(s.reason)] + lay_over(under, spans, reason, state),
                  key=lambda s: s.start)


# -- what the audit log says ----------------------------------------------------------------------------
class _Deleted(NamedTuple):
    at: datetime  # when; what came later is still there
    start: datetime
    end: datetime
    sensor: str | None = None
    zone: str | None = None
    received: bool = False  # it also took what was received in that time
    health: bool = False  # it could take health reports
    simulated: bool = False  # only simulated events


@dataclass
class _Log:
    deleted: list[_Deleted] = field(default_factory=list)
    ended: dict[Key, list[Span]] = field(default_factory=dict)  # consent, in core's time
    refused: dict[Key, set[str]] = field(default_factory=dict)  # UTC days


def _audit(core: CoreService) -> list[tuple[str, str, dict[str, Any]]]:
    return [(at, kind, json.loads(detail)) for at, kind, detail in core.db.execute(
        "SELECT at, kind, detail FROM audit WHERE kind IN ('data.deleted', 'privacy.forgotten', 'consent.granted', "
        "'consent.renewed', 'consent.cleared', 'consent.expired', 'restore.carried') OR "
        "(substr(kind, 1, 7)='reject.' AND detail LIKE '%\"day\": %') ORDER BY id")]


def _read_log(core: CoreService, rows: list[tuple[str, str, dict[str, Any]]], types: tuple[str, ...],
              viewer: bool) -> _Log:
    """A deletion that removed nothing does not count, nor one that removed only what cameras said of their view, or
    only passages at lines, unless that is asked for. For a viewer each does: they would be told whether there was an
    event, which may have been in a zone that is not shown."""
    def counted(kind: str) -> bool:
        return counts(types, kind)

    def touched(d: dict[str, Any]) -> bool:
        if d.get("views_only"):
            return counted("sensor.view")
        return not d.get("crossings_only") or any(map(counted, ("sensor.view", *CROSSED)))

    out = _Log()
    ends: dict[Key, datetime] = {}
    for at, kind, d in rows:
        if kind == "data.deleted":
            prefix = "" if isinstance(d["prefix"], bool) else d["prefix"]  # if it was no whole type, it may be any
            health = ("sensor.health".startswith(prefix) and d.get("reports", True) and d.get("health", True))
            if "types" in d:  # else the record is of an older version, or it was no known type
                reached = any(map(counted, d["types"]))
            else:
                reached = counted(prefix) or any(t.startswith(prefix) for t in types)
            if (d["removed"] or viewer) and (health or reached):
                # a record without its range may have been any
                out.deleted.append(_Deleted(parse_ts(at), parse_ts(d["since"]) if "since" in d else FIRST,
                                            parse_ts(d["until"]) if "until" in d else LAST, health=health,
                                            simulated=bool(d.get("simulated_only"))))
        elif kind == "privacy.forgotten":
            if viewer or d["removed"] and touched(d):
                out.deleted.append(_Deleted(parse_ts(at), parse_ts(d["since"]) if d["since"] else FIRST,
                                            parse_ts(d["until"]) if d["until"] else LAST,
                                            d["sensor"], d["zone"], received=True))
        elif kind == "restore.carried":
            if "since" in d:  # the replaced database had records of deletions or refusals, which were not taken over
                out.deleted.append(_Deleted(parse_ts(at), parse_ts(d["since"]), parse_ts(d["until"]), received=True,
                                            health=True))
        elif kind.startswith("reject."):
            if "day" in d and counted(d["event_type"]):
                out.refused.setdefault((d["node"], d["sensor"]), set()).add(d["day"])
        else:
            key, when = (d["node"], d["sensor"]), parse_ts(at)
            spans = out.ended.setdefault(key, [])
            if kind == "consent.expired":  # core refuses from the deadline on, and notes it a little later
                spans.append((min(when, ends.get(key, when)), LAST))
            elif spans and spans[-1][1] == LAST:
                spans[-1] = (spans[-1][0], when)
            if "ends" in d:
                ends[key] = parse_ts(d["ends"])
    row = core.db.execute("SELECT value FROM settings WHERE key='consents'").fetchone()
    for key, consent in json.loads(row[0]).items() if row else ():
        spans = out.ended.setdefault(named(*key.split("/", 1)), [])
        if consent["state"] == "expired":  # also if its record was pruned
            spans.append((parse_ts(consent["deadline"]), LAST))
    return out


def _dropped(core: CoreService, counted: Callable[[str], bool], since: datetime, refused: dict[Key, set[str]]) -> None:
    """What the edge refused to send, which it reports with the sensor and the type."""
    kind = core.storage.jtext("body", "metadata.dropped_event_type")
    for node, sensor, day, dropped in core.db.execute(
            f"SELECT DISTINCT node_id, sensor_id, substr(ts, 1, 10), {kind} FROM events "
            "WHERE event_type='audit.privacy_drop' AND ts>=?", (format_ts(since)[:10],)):
        if dropped and counted(dropped):
            refused.setdefault(named(node, sensor), set()).add(day)


def _kept_from(core: CoreService, now: datetime, viewer: bool) -> dict[str, datetime]:
    """By retention category: from when on nothing can have been swept. This goes by the records of the settings and
    the sweeps, and not by which events are left: those may be of any sensor. A sweep is recorded if it removed
    something, which may have been hidden from a viewer: for them there was one just before each change. That holds
    also for a core that is given its retention at the start: an earlier one may have swept by the stored setting."""
    days = core.retention.days
    out = {category: now - timedelta(days=n) for category, n in days.items()}
    # without its record a setting is not known: then it was the least that there can be
    before, swept = dict.fromkeys(days, 1) if core.audit_from() else DEFAULT_RETENTION, None
    for at, kind, detail in core.db.execute("SELECT at, kind, detail FROM audit WHERE kind IN ('retention.changed', "
                                            "'retention.sweep') ORDER BY id"):
        if kind == "retention.sweep":
            swept = at
            continue
        d = json.loads(detail)
        if last := at if viewer else swept:
            for category, n in {**DEFAULT_RETENTION, **d.get("was", before)}.items():
                out[category] = max(out[category], parse_ts(last) - timedelta(days=n))
        before, swept = d["days"], None
    return out


# -- one sensor -----------------------------------------------------------------------------------------
class _History:
    """What a camera said of itself, from `began` on: before that nothing was recorded."""

    def __init__(self, entry: dict, records: list[dict], pruned_to: datetime):
        self.began, self.present = LAST, entry["setup"]
        if not entry["described"]:
            self.changes = []
            return
        # it does so within the hour, so the first description also speaks for the time since it was first heard
        described, heard = parse_ts(entry["described"]), parse_ts(entry["expected"][0][0])
        self.began = max(min(described, heard) if described - heard <= DUE else described, pruned_to)
        self.changes = sorted(((parse_ts(r["after"]), parse_ts(r["at"]), r) for r in records
                               if parse_ts(r["at"]) >= self.began), key=lambda c: c[1])

    def when(self, test: Callable[[dict], bool | None]) -> tuple[Spans, Spans]:
        """The time in which it is so, and that in which it is not. A change happened between two descriptions, and
        nobody knows when: that time is in neither. What only one description said is a moment, and not nothing."""
        found: dict[bool | None, list[Span]] = {True: [], False: [], None: []}
        start = self.began
        for after, at, new in self.changes:
            was, now = test(new["was"]), test(new)
            if was != now:
                if start <= after:
                    found[was].append((start, after))
                start = at
        if start < LAST:
            found[test(self.present)].append((start, LAST))
        return Spans(found[True]), Spans(found[False])

    @property
    def first(self) -> dict | None:
        return self.changes[0][2]["was"] if self.changes else self.present


class _Sensor:
    """One sensor with all that is needed to say what it saw of any zone."""

    def __init__(self, key: Key, entry: dict | None, simulated: bool, expected: Spans, reports: list[Report]):
        self.key, self.entry, self.simulated, self.expected = key, entry, simulated, expected
        self.reports = sorted(reports, key=lambda r: r.stamp)
        self.stamps = [r.stamp for r in self.reports]
        self.arrived = sorted(reports, key=lambda r: r.received)
        self.history: _History | None = None
        self.can: tuple[Spans, Spans] | None = None  # when it could tell a vehicle, and when it could not
        self.hidden = False  # from a viewer
        self.known_from = self.counted_from = FIRST  # its own limits, as `Coverage` has them for all
        self.said: list[Stretch] = []

    def around(self, stamp: datetime) -> tuple[datetime | None, datetime | None]:
        """The last report before, and the first from then on."""
        i = bisect_left(self.stamps, stamp)
        return self.stamps[i - 1] if i else None, self.stamps[i] if i < len(self.stamps) else None

    def received_in(self, start: datetime, end: datetime) -> list[Span]:
        """The time stamped otherwise of which events came between these two instants, as the health reports that came
        then show. Events come in order, so those from before a report that was held back came no earlier than it."""
        out = []
        i = bisect_left(self.arrived, start, key=lambda r: r.received)
        near = self.arrived[max(0, i - 1):i + 1]
        if len(near) == 2 and near[1].received >= end and near[1].received - near[1].stamp > LIVE and (
                near[0].received - near[0].stamp > LIVE or near[1].received - end <= LIVE):
            out.append((near[0].stamp, near[1].stamp))  # it fell between two reports of a backlog, or into its start
        for i, r in enumerate(self.reports):
            if start <= r.received < end:
                late = i and r.received - r.stamp > LIVE  # then what came just before it may be from before `start`
                out.append((self.stamps[i - 1] if late else r.stamp, r.stamp if start <= r.stamp < end else
                            self.stamps[i + 1] if i + 1 < len(self.stamps) else max(r.stamp, end)))
        return out

    def _gone(self, d: _Deleted) -> list[Span]:
        start, end = d.start, min(d.end, d.at)
        if d.end > d.at:  # what it had sent may be ahead (a real clock by `LIVE`), but not of its next report
            stamps = [r.stamp for r in self.reports if r.received >= d.at and (self.simulated or r.stamp >= d.at)]
            end = min([d.end, *stamps, *([] if self.simulated else [d.at + LIVE])])
        if d.health:  # the reports at its edges may have been followed by one that is gone
            before, after = self.around(start)[0], self.around(end)[1]
            start = before if before and start - before <= GAP else start
            end = after if after and after - end <= GAP else end
        # `forget` takes what came from the full second on
        return [(start, end), *(self.received_in(d.start.replace(microsecond=0), min(d.end, d.at))
                                if d.received else ())]

    def lay_known(self, log: _Log, zone: str | None, what: str | None,
                  zones: Iterable[tuple[str, str, str]] | None) -> Spans:
        """The time of which counted events were deleted. `what`: see `_what`. `zones`: those that a viewer is shown."""
        out: list[Span] = []
        for d in log.deleted:
            if d.simulated and not self.simulated or d.sensor and d.sensor != self.key[1]:
                continue
            spans = self._gone(d)
            if d.zone:
                if zone is not None and zone != d.zone:
                    continue
                if zones is not None:
                    # Whether it took passages alone is not for a viewer: that depends on events of a hidden zone too
                    if not any((named(n, s), z) == (self.key, d.zone) for n, s, z in zones):
                        continue  # no figure for a viewer has events of it
                elif self.history and not self.history.when(
                        lambda setup, z=d.zone: z in cameras.places(setup, what))[0].spans:
                    spans = [(a, min(b, self.history.began)) for a, b in spans if a < self.history.began]
            out += spans
        return Spans(out)


# -- the answer -------------------------------------------------------------------------------------------
@dataclass
class Coverage:
    since: datetime
    until: datetime
    now: datetime
    site: list[SiteStretch]
    sensors: dict[Key, list[Stretch]]  # only the time in which each was expected
    changes: list[dict[str, Any]]  # newest first
    losses: list[dict[str, Any]]
    known_from: datetime | None  # None: the records of the whole period are still stored
    counted_from: datetime  # the same, never rounded: for the counts, and not to be shown
    changes_from: datetime | None  # None: the setup is known for the whole period, or this is for a viewer
    may_change: bool
    to_list: tuple[str, ...]  # the zones that a list by zone names, also if nothing was counted in them
    lines_to_list: tuple[str, ...]  # the same for the lines: neither list ever names what is only in the other
    _zone_names: tuple[str, ...] | None
    _of_zone: Callable[[str], tuple[list[SiteStretch], Spans, list[Note]]]
    _of_line: Callable[[str], tuple[list[SiteStretch], Spans, list[Note]]]
    pending: Spans = field(default_factory=Spans)  # of which a silent node may still hold something back
    notes: list[Note] = field(default_factory=list)  # newest first; they change no state and no time
    by_hour: bool = False  # `notes` are by whole hours
    lines_now: frozenset[str] = frozenset()  # what the cameras last reported, a silent one too; none for a viewer
    no_vehicles: bool = False  # with `any_kind`: a camera of these can tell no vehicle, for some of the time
    # when something that belongs to this was given to a limited account and cannot be shown now
    not_shown: Spans = field(default_factory=Spans)
    zoned: Spans | None = None  # when something that it was given may have been a zone; None: this is not about that

    def over(self, periods: Iterable[tuple[Hashable, datetime, datetime]]) -> dict[Hashable, Times]:
        return over(self.site, periods)

    def left_out(self, periods: Iterable[tuple[Hashable, datetime, datetime]], *, days: bool = False) -> set[Hashable]:
        """The hours (or days) that must not be learned from or judged."""
        return left_out(self.site, periods, days=days)

    def spans(self) -> Spans:
        """The time that was not watched or is not known, for the detectors: also all time outside the period."""
        return unwatched(self.site)

    @cached_property
    def zones(self) -> dict[str, list[SiteStretch]] | None:
        """The same as `site` for each zone that a camera names or named; None for a viewer."""
        return None if self._zone_names is None else {zone: self.of_zone(zone) for zone in self._zone_names}

    @cached_property
    def lines(self) -> dict[str, list[SiteStretch]] | None:
        """`zones` for the lines that a camera counts at or counted at."""
        return None if self._zone_names is None else {line: self.of_line(line) for line in self.lines_to_list}

    def of_zone(self, zone: str) -> list[SiteStretch]:
        """The same as `site` for one zone. For a viewer it is that of the cameras which show them the zone now."""
        return self._of_zone(zone)[0]

    def of_line(self, line: str) -> list[SiteStretch]:
        """The same as `site` for the passages at one line. A zone of the same name, on another camera, is not in it."""
        return self.about_line(line)[0]

    def about_line(self, line: str) -> tuple[list[SiteStretch], Spans, list[Note]]:
        """`of_line` with the `pending` and the `notes` of the cameras of that line."""
        return self._of_line(line)

    def pending_in(self, zone: str | None) -> Spans:
        """`pending` for the cameras of one zone; None: for all."""
        return self.pending if zone is None else self._of_zone(zone)[1]

    def notes_in(self, zone: str | None) -> list[Note]:
        """`notes` for the cameras of one zone; None: for all."""
        return self.notes if zone is None else self._of_zone(zone)[2]

    @cached_property
    def times(self) -> Times:
        return self.over([("all", self.since, self.until)])["all"]

    def unseen(self, *, now: bool = False) -> bool:
        """`now`: at the end of the period, and not at any time in it."""
        return self.not_shown.hits(self.until - timedelta(microseconds=1) if now else self.since, self.until)

    def no_zone(self, *, now: bool = False) -> bool:
        """This is of visits, and nothing that a limited account was given is a zone."""
        return self.zoned is not None and not self.unseen(now=now) and not self.zoned.hits(
            self.until - timedelta(microseconds=1) if now else self.since, self.until)

    @property
    def state_now(self) -> str | None:
        """None if the period is over."""
        return self.site[-1].state if self.site and self.until >= self.now else None

    @cached_property
    def gaps(self) -> list[Gap]:
        """Newest first. Sensors with the same gap share one."""
        same: dict[tuple, list[Key]] = {}
        for key, stretches in self.sensors.items():
            for s in stretches:
                if s.reason:
                    same.setdefault(tuple(s), []).append(key)
        for gap in joined(Stretch(s.start, s.end, state, reason) for s in self.site
                          for sensor, state, reason in s.missing if sensor is None):
            same.setdefault(tuple(gap), [])
        return [Gap(*what, tuple(sorted(same[what]))) for what in sorted(same, reverse=True)]

    def as_json(self, limit: int | None = 100) -> dict[str, Any]:
        def times(t: Times) -> dict[str, Any]:
            return {"state": t.state, **t.seconds()}

        def sensor(key: Key) -> dict[str, str]:
            return {"node_id": key[0], "sensor_id": key[1]}

        rows = []
        for key, stretches in sorted(self.sensors.items()):
            t = times(over(stretches, [("all", self.since, self.until)])["all"])
            del t["some_s"]
            rows.append({**sensor(key), **t})
        gaps, notes = (rows_[:limit] for rows_ in (self.gaps, self.notes))
        return {"since": format_ts(self.since), "until": format_ts(self.until), **times(self.times),
                "now": self.state_now, "may_change": self.may_change,
                "known_from": self.known_from and format_ts(self.known_from),
                "changes_from": self.changes_from and format_ts(self.changes_from),
                "gaps": [{"from": format_ts(g.start), "to": format_ts(g.end), "state": g.state, "reason": g.reason,
                          "sensors": [sensor(key) for key in g.sensors]} for g in gaps],
                "gaps_more": len(self.gaps) - len(gaps),
                "notes": [{"from": format_ts(n.start), "to": format_ts(n.end), "what": n.what,
                           "sensors": [sensor(key) for key in n.sensors]} for n in notes],
                "notes_more": len(self.notes) - len(notes), **({"notes_by_hour": True} if self.by_hour else {}),
                "sensors": rows, "changes": self.changes,
                "losses": self.losses, "rule": RULE}


def coverage(core: CoreService, since: datetime, until: datetime, now: datetime, scope: Scope,
             *more: Scope) -> Coverage:
    """See the module. `now` is the time that the counts go by. Call it within `core.snapshot()` together with the
    counts it is for, or a backlog that lands in between makes time watched whose events were not counted. With `more`
    than one scope, for figures that need different sensors: watched only while each of them was."""
    since = min(max(since, FIRST + 30 * DAY), LAST - 30 * DAY)  # so that a little can be added to any time
    with core.snapshot():
        shared: dict = {}  # what is the same for each is read once: 20 rules may need 20 scopes
        until = max(since, min(until, now))
        return _together([_whole_hours(core, _Reader(core, since, until, now, one, shared).read(), one)
                          for one in (scope, *more)])


def watching(core: CoreService, kind: str, sensors: Iterable[Key], now: datetime,
             within: timedelta) -> dict[Key, str]:
    """For each sensor that sends `kind`: whether it is reporting now, one of watched, not_watched and unknown.
    `within`: how far back is looked, so that a silence that began a while ago is seen."""
    asked = sorted(set(sensors))
    found = coverage(core, now - within, now, now, Scope((kind,), sensors=tuple(asked))).sensors if asked else {}
    said = {k: v[-1].state for k, v in found.items() if v and v[-1].end >= now}
    return {(n, s): said.get(named(n, s), "unknown") for n, s in asked}


def _hour_end(at: datetime, tz: tzinfo) -> datetime:
    start = hour_floor(at, tz)
    return at if start == at else start + timedelta(hours=1)


def _whole_hours(core: CoreService, cov: Coverage, scope: Scope) -> Coverage:
    """The same for somebody who is not told of single events: the end of a dark view is when a light was switched on.
    Each note is widened to whole hours and then cut to the period, and so is the moment in which a view was taken as
    right. The rest of the hours at its two ends is read too: else who asks for one minute after the other would find
    the one in which it began."""
    if scope.hours is None and scope.viewer_zones is None:
        return cov
    tz = scope.hours or timezone.utc
    since, until = hour_floor(cov.since, tz), _hour_end(cov.until, tz)
    if not core.db.execute("SELECT 1 FROM events WHERE event_type='sensor.view' AND ts>=? AND ts<=? LIMIT 1", (
            sort_key(format_ts(since - SPEAKS)), sort_key(format_ts(until + REACHES)))).fetchone():
        return replace(cov, by_hour=True)
    ends = [_Reader(core, a, b, cov.now, scope, {}).read()
            for a, b in ((since, cov.since), (cov.until, min(until, cov.now))) if a < b]

    def widened(all_of: Iterable[list[Note]]) -> list[Note]:
        found = ((key, n.what, max(hour_floor(n.start, tz), cov.since), min(_hour_end(n.end, tz), cov.until))
                 for notes in all_of for n in notes for key in n.sensors)
        return _notes(f for f in found if f[2] < f[3])

    def of_zone(name: str) -> tuple[list[SiteStretch], Spans, list[Note]]:
        site, pending, notes = cov._of_zone(name)
        return site, pending, widened([notes, *(end.notes_in(name) for end in ends)])

    def of_line(name: str) -> tuple[list[SiteStretch], Spans, list[Note]]:
        site, pending, notes = cov._of_line(name)
        return site, pending, widened([notes, *(end.about_line(name)[2] for end in ends)])

    def hour(change: dict[str, Any]) -> dict[str, Any]:
        at, after = (hour_floor(parse_ts(change[k]), tz) for k in ("at", "after"))
        return {**change, "at": format_ts(max(at, cov.since)), "after": format_ts(after)}

    taken: list[dict[str, Any]] = []
    for change in (hour(c) for part in (cov, *ends) for c in part.changes if c["what"] == "view_taken"):
        taken += [change] if change not in taken else []
    return replace(cov, by_hour=True, notes=widened([cov.notes, *(end.notes for end in ends)]), _of_zone=cache(of_zone),
                   _of_line=cache(of_line),
                   changes=sorted([*(c for c in cov.changes if c["what"] != "view_taken"), *taken],
                                  key=lambda c: parse_ts(c["at"]), reverse=True))


def _notes(found: Iterable[tuple[Key, str, datetime, datetime]]) -> list[Note]:
    """Newest first. Cameras with the same note share one; what touches or overlaps is one."""
    each: dict[tuple[Key, str], list[Span]] = {}
    for key, what, a, b in found:
        each.setdefault((key, what), []).append((a, b))
    same: dict[tuple[datetime, datetime, str], list[Key]] = {}
    for (key, what), spans in each.items():
        for a, b in Spans(spans).spans:
            same.setdefault((a, b, what), []).append(key)
    return [Note(*when, tuple(sorted(same[when]))) for when in sorted(same, reverse=True)]


def _together(answers: Sequence[Coverage]) -> Coverage:
    first, *more = answers
    if not more:
        return first

    def rows(name: str) -> list[dict[str, Any]]:
        return list({json.dumps(row, sort_keys=True): row for c in answers for row in getattr(c, name)}.values())

    def newest(*limits: datetime | None) -> datetime | None:
        return max((at for at in limits if at), default=None)

    sensors = {}
    for key in {key for c in answers for key in c.sensors}:
        site = combine({i: c.sensors.get(key, []) for i, c in enumerate(answers)}, first.since, first.until)
        sensors[key] = joined(
            Stretch(s.start, s.end, s.state, next((why for _, state, why in s.missing if state == s.state), None))
            for s in site if not any(n is None for n, *_ in s.missing))
    return Coverage(
        first.since, first.until, first.now, combine_totals([c.site for c in answers], first.since, first.until),
        sensors, sorted(rows("changes"), key=lambda c: parse_ts(c["at"]), reverse=True), rows("losses"),
        newest(*(c.known_from for c in answers)), max(c.counted_from for c in answers),
        newest(*(c.changes_from for c in answers)), any(c.may_change for c in answers), (), (), None,
        lambda name: ([], Spans(), []), lambda name: [],
        by_hour=any(c.by_hour for c in answers),
        notes=_notes((key, n.what, n.start, n.end) for c in answers for n in c.notes for key in n.sensors))


class _Reader:
    def __init__(self, core: CoreService, since: datetime, until: datetime, now: datetime, scope: Scope,
                 shared: dict[tuple, Any]):
        self.shared = shared
        self.viewer, self.whole = scope.viewer_zones is not None, scope.types == EVERYTHING
        self.what = _what(scope.types)
        if self.viewer:  # that there are such events is not for a viewer
            scope = replace(scope, types=tuple(t for t in scope.types if not t.startswith(cameras.OPERATOR_TYPES)))
        self.limited = isinstance(scope.viewer_zones, Places)
        if self.limited:  # nothing else counts in one of these (`_in_zones`), so nothing else can be missing
            scope, self.whole = replace(scope, types=tuple(t for t in scope.types if t.startswith(IN_PLACES))), False
        self.core, self.since, self.until, self.now, self.scope = core, since, until, now, scope
        self.of_cameras = scope.sensors is None and (
            not scope.others or any(t.startswith(("vision", "sensor", "audit", "node")) for t in scope.types))
        self.forgotten = self._once(("forgotten",), core.forgotten_since)
        # a viewer is told nothing of a forgotten node: it is as if it had never been there
        self.names: dict[Key, Key] = {named(*pair): pair for pair in self._once(("sensors",), core._sensors)
                                      if not (self.viewer and pair[0] in self.forgotten)}
        self.listed = cameras.load(core)
        self.kept_from = self._once(("kept", self.viewer), lambda: _kept_from(self.core, self.now, self.viewer))
        # before `_only_those_of`: a place that cannot be shown now may be of a sensor that has no other
        # Whether one that never said what it is stands on the list goes by all that it sent, so it is none of these
        self.entries = {key: e for e in (self.listed or {"cameras": []})["cameras"]
                        if e["setup"] and (key := (e["node"], e["sensor"])) in self.names}
        if self.limited:
            self._only_those_of(scope.viewer_zones)
        self.found: dict[Key, _Sensor] = {}
        self.sent: dict[Key, set[str] | None] = {}
        self.unsure: set[Key] = set()  # nothing tells whether these send what is counted
        self.no_vehicles = False  # see `Coverage`

    def _only_those_of(self, places: Places) -> None:
        """Every other sensor is as if it had never been there. The list of cameras counts as full only for one of these
        that is missing from it. Whether a sensor that never described itself is on the list goes by all that it sent,
        so it is not looked up there."""
        # a visit is never at a line, so a camera of which these were only lines all the time cannot have missed one
        mine = {place[:2] for place in places if self.what != "zone" or self._was(place, "zone")}
        self.names = {key: pair for key, pair in self.names.items() if pair in mine}
        if self.listed:
            listed = [e for e in self.listed["cameras"] if (e["node"], e["sensor"]) in {named(*pair) for pair in mine}]
            told = {(e["node"], e["sensor"]) for e in listed if e["setup"]}
            kinds = {key: cameras.kind(self.core, *pair, cameras._simulated(self.core, *pair), *_in_zones(places))
                     for key, pair in self.names.items() if key not in told}
            full = self.listed["full"] and any(
                kinds[key] == "camera" for key in kinds.keys() - {(e["node"], e["sensor"]) for e in listed})
            # of two entries for one sensor the later one counts
            listed += filter(None, (cameras.undescribed(self.core, *self.names[key])
                                    for key, kind in kinds.items() if kind == "unknown"))
            self.listed = {"cameras": listed, "full": full}

    def _not_shown(self, zone: str | None) -> Spans:
        """The time in which a place of a limited account that this is about cannot be shown now. A count without it is
        not complete, and must not look so. A place that was certainly no zone then is missing in no count of visits."""
        out: list[Span] = []
        for place in self.scope.viewer_zones.missing if self.limited else ():
            if zone in (None, redact(place[2])[:64]) and self._named_by_filter(named(*place[:2])):
                if not self._of_visits():
                    return Spans([(FIRST, LAST)])
                out += () if self._is_contact(place) else _rest(self._never(place, "zone")).spans
        return Spans(out)

    # -- what a place of a limited account was ----------------------------------------------------------------
    def _of_visits(self) -> bool:
        """Whether nothing is counted but visits, which are at zones only: not at a line, nor at a door."""
        return bool(self.scope.types) and all(t.startswith(COUNTED) for t in self.scope.types) and self.what == "zone"

    def _is_contact(self, place: Place) -> bool:
        """Whether its sensor is certainly no camera, by what it says of itself and what it sent there."""
        pair = place[:2]
        return self._once(("contact", place), lambda: cameras.kind(
            self.core, *pair, cameras._simulated(self.core, *pair), *_in_zones(Places((place,))))) == "other"

    def _turns(self, place: Place) -> list[tuple[datetime, str | None]]:
        """What it was, a zone or a line, from when on, by the first description that says so. The first of these also
        speaks for the time before, back to where the records begin. While its camera did not name it, it was what it
        had been before: that it was masked for a while is not for a viewer, nor that this could not be told."""
        def find() -> list[tuple[datetime, str | None]]:
            lines = self._once(("lines",), lambda: cameras.line_names(self.core))
            now = "line" if place in lines else "zone"
            key, name = named(*place[:2]), redact(place[2])[:64]
            entry = self.entries.get(key)
            if not entry:
                return self._turns_reported(place, now)
            history = self._history(key, entry)
            said = [(history.began, history.first), *((at, new) for _, at, new in history.changes)]
            kinds = [(at, "zone" if name in setup["zones"] else "line") for at, setup in said
                     if name in cameras.places(setup)]
            out = [turn for i, turn in enumerate(kinds) if not i or turn[1] != kinds[i - 1][1]]
            if not out:
                return [(FIRST, now)]
            # before the records it may have been either, if the camera was there
            out[0] = (history.began if parse_ts(entry["expected"][0][0]) < history.began else FIRST, out[0][1])
            if out[-1][1] != now and place in self.scope.viewer_zones:
                out.append((parse_ts(entry["taken"]), now))  # the records are some minutes behind what it reports
            return out
        return self._once(("turns", place), find)

    def _turns_reported(self, place: Place, now: str) -> list[tuple[datetime, str | None]]:
        """Of a sensor that never said what it is, core has no record. What it reported of this place tells it, and
        nothing else that it sent. The first of these also speaks for the time before, back to where they are kept from:
        that goes by the settings, so it is the same if the place was masked at first. If the sensor was heard earlier
        than that, nothing tells what the place was then: None."""
        def find() -> dict[Place, list[tuple[datetime, str]]]:
            only, names = _in_zones(tuple(p for p in (*self.scope.viewer_zones, *self.scope.viewer_zones.missing)
                                          if named(*p[:2]) not in self.entries))
            out: dict[Place, list[tuple[datetime, str]]] = {}
            for node, sensor, zone, ts, kind in self.core.db.execute(
                    "SELECT node_id, sensor_id, zone, ts, event_type FROM events WHERE event_type IN "
                    f"('sensor.lines', 'sensor.zones') AND zone IS NOT NULL{only} ORDER BY ts, rowid", names):
                turns = out.setdefault((node, sensor, zone), [])
                was = "line" if kind == "sensor.lines" else "zone"
                if not turns or turns[-1][1] != was:
                    turns.append((parse_ts(ts), was))
            return out
        turns = self._once(("reported",), find).get(place)
        if not turns:
            return [(FIRST, now)]
        (heard,) = self.core.db.execute("SELECT MIN(ts) FROM events WHERE event_type='sensor.health' AND node_id=? AND "
                                        "sensor_id=?", place[:2]).fetchone()
        kept, _ = self._stored_from(("sensor.lines", "sensor.zones"))
        if not heard or parse_ts(heard) >= kept:
            return [(FIRST, turns[0][1]), *turns[1:]]
        old = sum(at <= kept for at, _ in turns) or 1  # some may wait for the next sweep
        return [(FIRST, None), (kept, turns[old - 1][1]), *turns[old:]]

    def _doubtful_from(self, place: Place, at: datetime) -> datetime:
        """From when on it may have been what a description at this time says: for as long as one takes, and for as long
        as the camera had not been heard before."""
        since = at - DUE

        def find() -> datetime:
            (last,) = self.core.db.execute(
                "SELECT MAX(ts) FROM events WHERE event_type='sensor.health' AND node_id=? AND sensor_id=? AND ts<=?",
                (*place[:2], sort_key(format_ts(since)))).fetchone()
            return parse_ts(last) if last and since - parse_ts(last) > GAP else since
        return self._once(("doubtful", place[:2], at), find)

    def _never(self, place: Place, what: str) -> Spans:
        """When it was certainly no zone (or no line), but the other. What was seen there tells more than the records: a
        description that core could not read is in none."""
        def find() -> Spans:
            turns = self._turns(place)
            ends = [self._doubtful_from(place, at) for at, _ in turns[1:]] + [LAST]
            out = Spans((at, end) for (at, was), end in zip(turns, ends, strict=True)
                        if was not in (what, None) and at < end)
            wrong = [(seen[0] - DUE, seen[1] + DUE) for a, b in out.clipped(self.since, self.until)
                     if (seen := self._seen_within(place, what, a, b))]
            return _rest(_rest(out), Spans(wrong)) if wrong else out
        return self._once(("never", place, what), find)

    def _seen_within(self, place: Place, what: str, start: datetime, end: datetime) -> Span | None:
        """The first and the last visit (or passage) there in this time. Only a day that is not all within it is asked
        for again: what was seen earlier or later on that day tells nothing of this time."""
        seen: list[datetime] = []
        for first, last in self._seen_at(what).get(place, ()):
            if first >= start and last < end:
                seen += first, last
            elif first < end and last >= start:
                kinds = SEEN_AT[what]
                row = self.core.db.execute(
                    f"SELECT MIN(ts), MAX(ts) FROM events WHERE event_type IN ({', '.join('?' * len(kinds))}) "
                    "AND ts>=? AND ts<? AND node_id||''=? AND sensor_id||''=? AND zone=?",
                    (*kinds, *(sort_key(format_ts(at)) for at in (max(first, start), min(last, end))), *place)
                ).fetchone()
                seen += (parse_ts(ts) for ts in row if ts)
        return (min(seen), max(seen)) if seen else None

    def _seen_at(self, what: str) -> dict[Place, list[Span]]:
        """The first and the last visit (or passage) of each day of the period in each of the places that are shown, if
        it was ever anything else."""
        def find() -> dict[Place, list[Span]]:
            only, names = _in_zones(Places(tuple(
                p for p in self.scope.viewer_zones if any(was not in (what, None) for _, was in self._turns(p)))))
            kinds = SEEN_AT[what]
            out: dict[Place, list[Span]] = {}
            for node, sensor, zone, first, last in self.core.db.execute(
                    f"SELECT node_id, sensor_id, zone, MIN(ts), MAX(ts) FROM events WHERE event_type IN "
                    f"({', '.join('?' * len(kinds))}) AND ts>=? AND ts<=?{only} "
                    "GROUP BY node_id, sensor_id, zone, substr(ts, 1, 10)",
                    (*kinds, *(sort_key(format_ts(at)) for at in (self.since, self.until)), *names)):
                out.setdefault((node, sensor, zone), []).append((parse_ts(first), parse_ts(last)))
            return out
        return self._once(("seen", what), find)

    def _was(self, place: Place, what: str) -> bool:
        """Whether it was, or may have been, a zone (or a line) at any time of the period in which its camera was
        expected."""
        entry, maybe = self.entries.get(named(*place[:2])), _rest(self._never(place, what))
        return any(maybe.hits(a, b) for a, b in (
            self._expected_in(entry) if entry else Spans([(FIRST, LAST)])).clipped(self.since, self.until))

    def _had(self, key: Key, zone: str | None) -> Spans:
        """`_names_zone` for a limited account, of the places that it was given: when one of them certainly was."""
        return Spans(s for place in self._of(key, zone) for s in self._surely(place).spans)

    def _surely(self, place: Place) -> Spans:
        turns = self._turns(place)
        begins = [FIRST, *(self._doubtful_from(place, at) for at, _ in turns[1:])]
        ends = [at for at, _ in turns[1:]] + [LAST]
        return _rest(Spans((a, b) for (_, was), a, b in zip(turns, begins, ends, strict=True) if was != self.what))

    def _of(self, key: Key, zone: str | None) -> list[Place]:
        return [p for p in self.scope.viewer_zones if named(*p[:2]) == key and zone in (None, redact(p[2])[:64])]

    def _never_any(self, key: Key) -> Spans:
        """When all that was given of this camera were certainly lines: then it can have missed no visit."""
        return _rest(Spans(s for place in self._of(key, None) for s in _rest(self._never(place, "zone")).spans))

    def _either(self, key: Key) -> Spans:
        """When one of them may have been a zone or a line, beside one that certainly was a zone. The figure of the
        first is not certain, so the total is not, though the camera watched."""
        either = Spans(s for place in self._of(key, None)
                       for s in _rest(self._surely(place), self._never(place, "zone")).spans)
        return _rest(_rest(self._had(key, None)), _rest(either))

    def _once(self, key: tuple, make: Callable[[], Any]) -> Any:
        if key not in self.shared:
            self.shared[key] = make()
        return self.shared[key]

    def counted(self, event_type: str) -> bool:
        return counts(self.scope.types, event_type)

    def _stored_from(self, types: tuple[str, ...]) -> tuple[datetime, datetime]:
        """From when on every health report and every event of these types is still stored: as it may be told, and as it
        is."""
        kept = {RETENTION_CAP.get(t, "standard") for t in {*EVENT_TYPES, *RETENTION_CAP} if t.startswith(types)}
        # asked for a little more than the period, to tell a limit at its start from none
        exact = max(self.since - GAP, self._pruned_to(),
                    *(self.kept_from[category] for category in {"standard", "long", "audit", *kept}))
        if not self.viewer or exact <= self.since - GAP:
            return exact, exact
        # it may come from the time of a record: from the next full hour on
        return max(exact, min(self.now, cameras._hour(exact) + DUE)), exact

    # -- what a sensor sends ------------------------------------------------------------------------------
    def _sends(self, key: Key) -> set[str] | None:
        """The families of what it sends, by the newest thing it sent that may be known of, else by what it says it is.
        None if neither tells. What is said of a refusal is nothing it sent."""
        if key not in self.sent:
            self.sent[key] = self._find_sent(self.names[key]) if key in self.names else None
        return self.sent[key]

    def _find_sent(self, pair: tuple[str, str]) -> set[str] | None:
        only, names = _without(cameras.OPERATOR_TYPES if self.viewer else (), self.scope.viewer_zones)
        marks = ", ".join("?" * len(OPERATING))
        source = self.scope.synthetic
        clause = "" if source is None else f"AND synthetic={int(source)} "
        newest = self.core.db.execute(
            f"SELECT event_type FROM events WHERE node_id=? AND sensor_id=? {clause}AND event_type NOT IN ({marks}) "
            f"AND NOT (event_type>='audit.' AND event_type<'audit/'){only} ORDER BY rowid DESC LIMIT 1",
            (*pair, *OPERATING, *names)).fetchone()
        if newest:
            family = newest[0].split(".")[0]
        else:
            row = self.core.db.execute(f"SELECT body FROM events WHERE node_id=? AND sensor_id=? {clause}AND "
                                       "event_type='sensor.adapter' ORDER BY rowid DESC LIMIT 1", pair).fetchone()
            says = conforming("sensor.adapter", json.loads(row[0])["metadata"]) if row else {}
            family = ADAPTERS.get(says.get("adapter"))
            if family is None:
                return None
        out = {family, "rf"} if family == "wireless" else {family}
        # there are few of these, so they are looked for by their type
        return out | {t[:-1] for t in ("presence.", "wireless.") if t in self.scope.types and self.core.db.execute(
            f"SELECT 1 FROM events WHERE event_type>=? AND event_type<? AND node_id||''=? AND sensor_id||''=? "
            f"{clause}{only} "
            "LIMIT 1", (t, f"{t[:-1]}/", *pair, *names)).fetchone()}

    def _types_of(self, s: _Sensor, *, maybe: bool) -> tuple[str, ...]:
        """What is counted of this one. `maybe`: also what it may have sent, if nothing tells what it sends."""
        if self.limited:  # a deletion of what it does not send is about something else, and not to be told
            both = self._sends_both(self.names.get(s.key, s.key), camera=s.entry is not None)
            return tuple(t for t in self.scope.types if both or t.startswith("vision." if s.entry else "contact."))
        if not self.whole:
            return self.scope.types
        sends = self._sends(s.key)
        if sends is None:
            sends = {t[:-1] for t in SOON_GONE} if maybe and not (s.entry and s.entry["kind"] == "camera") else set()
        return tuple(t for t in self.scope.types if t in LISTED or t[:-1] in sends)

    def _sends_both(self, pair: tuple[str, str], *, camera: bool) -> bool:
        """Whether a camera also reports contacts in the places that are given, or what is on the list as none has one
        of them as a zone. That lasts longer than what it saw there, which may be all gone. For a contact there is no
        such sign, but its place is not shown any more without one (`AlertRules.zones_shown`)."""
        places = [place for *where, place in self.scope.viewer_zones if (*where,) == pair]
        kinds = ("event_type>='contact.' AND event_type<'contact/'" if camera else
                 "event_type IN ('sensor.zones', 'sensor.lines')")
        return bool(places) and self.core.db.execute(
            f"SELECT 1 FROM events WHERE {kinds} AND node_id||''=? AND sensor_id||''=? "
            f"AND zone IN ({', '.join('?' * len(places))}) LIMIT 1", (*pair, *places)).fetchone() is not None

    def _log_of(self, types: tuple[str, ...]) -> _Log:
        rows = self._once(("audit",), lambda: _audit(self.core))
        return self._once(("log", types, self.viewer), lambda: _read_log(self.core, rows, types, self.viewer))

    # -- which sensors ----------------------------------------------------------------------------------
    def _expected(self) -> dict[Key, tuple[dict | None, bool, Spans]]:
        """(entry of the list, simulated, when it is expected) of each sensor the figure is made of."""
        entries = {(e["node"], e["sensor"]): e for e in (self.listed or {"cameras": []})["cameras"]
                   if not (self.viewer and e["forgotten"])}
        if self.viewer:
            entries = {key: e for key, e in ((key, self._for_viewer(key, e)) for key, e in entries.items()) if e}
        found = {key: (e, e["simulated"], self._expected_in(e)) for key, e in entries.items()}
        if self.scope.sensors is None:
            wanted = found if self.of_cameras else {}
            if self.scope.others:
                wanted = {**wanted, **self._others(entries)}
            wanted = {key: w for key, w in wanted.items() if self._named_by_filter(key)}
            if self.scope.synthetic is None:
                # simulated cameras stand in only while there is no real one, other sensors only while nothing is real
                # (a real camera of another zone does not stand for the one that looks at this zone)
                real = [(e, when) for key, (e, simulated, when) in wanted.items()
                        if not simulated and key not in self.unsure and self._may_cover(key, e, self.scope.zone)]
                free = {cams: _rest(Spans(s for e, when in real if e or not cams for s in when.spans))
                        for cams in (True, False)}
                wanted = {key: (e, simulated, Spans(s for a, b in free[bool(e)].spans for s in when.clipped(a, b))
                                if simulated else when) for key, (e, simulated, when) in wanted.items()}
        else:
            wanted = {}
            for key in {named(*pair) for pair in self.scope.sensors}:
                if key in found:
                    wanted[key] = found[key]
                elif unlisted := self._unlisted(key):
                    wanted[key] = None, *unlisted
                elif not self.viewer:  # nothing was ever heard; a viewer's may be of a forgotten node
                    wanted[key] = None, bool(self.scope.synthetic), Spans([(FIRST, LAST)])
        return {key: w for key, w in wanted.items() if self.scope.synthetic in (None, w[1])}

    def _named_by_filter(self, key: Key) -> bool:
        return all(want is None or redact(want)[:64] == name
                   for want, name in zip((self.scope.node, self.scope.sensor), key, strict=True))

    def _others(self, entries: dict[Key, dict]) -> dict[Key, tuple[None, bool, Spans]]:
        """The sensors on no list that report their health and send what is counted, or may do so: a radio that failed
        before its first reading is missing too. A sensor of which something counted was refused sends it."""
        families = {t.split(".")[0] for t in self.scope.types}
        near = None
        if self.scope.zone is not None:
            only, names = _in_zones(self.scope.viewer_zones)
            near = {named(*pair) for pair in self.core.db.execute(
                "SELECT DISTINCT node_id, sensor_id FROM events WHERE event_type>='contact.' AND event_type<'contact/'"
                f" AND zone=?{only}", (self.scope.zone, *names))}
        out: dict[Key, tuple[None, bool, Spans]] = {}
        for key in self.names:
            entry = entries.get(key)
            if entry and (self.of_cameras or entry["kind"] != "unknown"):
                continue
            if near is not None and key not in near or not self._named_by_filter(key):
                continue
            if not families & {"sensor", "audit", "node"} and key not in self.log.refused:  # else it does
                sends = self._sends(key)
                if sends is None and families - {"vision"} and not self.scope.known:  # may be a camera: on the list
                    self.unsure.add(key)
                elif not sends or not sends & families:
                    continue
            if entry:  # an admin may have removed it
                out[key] = None, entry["simulated"], self._expected_in(entry)
            elif unlisted := self._unlisted(key):
                out[key] = None, *unlisted
        return out

    def _for_viewer(self, key: Key, entry: dict) -> dict | None:
        """The list may know that it is a camera only from an event that the viewer is not shown."""
        if entry["setup"] or key not in self.names:
            return entry
        kind = cameras.kind(self.core, *self.names[key], entry["simulated"], *_in_zones(self.scope.viewer_zones))
        return None if kind == "other" else {**entry, "kind": kind}

    def _expected_in(self, entry: dict) -> Spans:
        """When a camera is expected. A viewer is not told when its node was forgotten or came back, because that is the
        receipt of whatever it sent first: once it is back, it is as if it had only been silent."""
        away = entry["away"] if self.viewer else []
        return Spans((parse_ts(a), parse_ts(b) if b else LAST) for a, b in [*entry["expected"], *away])

    def _unlisted(self, key: Key) -> tuple[bool, Spans] | None:
        """A sensor that is no camera is on no list: it is expected from the first report that is stored, until its node
        is forgotten. None if there is no report."""
        # A simulated sensor may reuse a live sensor's name. Scope its first heartbeat too.
        source = self.scope.synthetic
        clause = "" if source is None else f"AND synthetic={int(source)} "
        row = key in self.names and self.core.db.execute(
            "SELECT ts, synthetic FROM events WHERE event_type='sensor.health' AND node_id=? AND sensor_id=? "
            f"{clause}ORDER BY ts LIMIT 1", self.names[key]).fetchone()
        if not row:
            return None
        first = parse_ts(row[0])
        return bool(row[1]), Spans([(first if first > self.health_from + GAP else FIRST,
                                     self.forgotten.get(self.names[key][0], LAST))])

    def _sensor(self, key: Key, entry: dict | None, simulated: bool, expected: Spans) -> _Sensor:
        def heard() -> tuple[_Sensor, list[Stretch]]:
            reports = self.core.health_reports(*self.names[key], self.since, self.until, synthetic=simulated) \
                if key in self.names else []
            return (_Sensor(key, entry, simulated, expected, reports),
                    replay(reports, self.since, self.until, self.now, judge_clock=not simulated))
        s, said = self._once(("replayed", key, simulated), heard)
        s = copy(s)  # the same reports, for this question
        s.entry, s.expected = entry, expected
        s.hidden = self.viewer and entry is not None and not self._heard_lately(key)
        if entry and s.reports:  # expected, and a report came since: what was sent before it has come as well
            said = [t._replace(state=NOT_WATCHED, reason="silent") if t.reason == "not_heard" and t.end <= s.stamps[0]
                    else t for t in said]
        s.said = said
        return s

    def _heard_lately(self, key: Key) -> bool:
        """After this long core no longer shows a viewer the zones of a camera (`AlertRules.zones_shown`)."""
        row = key in self.names and self.core.db.execute(
            "SELECT received_at FROM events WHERE node_id=? AND sensor_id=? AND event_type='sensor.health' "
            "ORDER BY rowid DESC LIMIT 1", self.names[key]).fetchone()
        days = min(cameras.ZONES_DAYS, self.core.retention.days["short"])
        return bool(row) and parse_ts(row[0]) >= self.now - timedelta(days=days)

    # -- what they could see ------------------------------------------------------------------------------
    def _pruned_to(self) -> datetime:
        """From when on no record of a setup can have been pruned."""
        return self._once(("audit_from",), self.core.audit_from) or FIRST

    def _vehicle_days(self, s: _Sensor) -> list[str] | None:
        """First and last day of the vehicle events from before the first description. A viewer's come from the events
        that they may know of: the days on the list would tell of others."""
        if not self.viewer:
            return s.entry["vehicles_before"]
        if s.key not in self.names or s.history.began <= max(self.since, s.expected.spans[0][0]):
            return None
        only, names = _in_zones(self.scope.viewer_zones)
        first, last = self.core.db.execute(
            f"SELECT MIN(ts), MAX(ts) FROM events WHERE node_id=? AND sensor_id=? AND synthetic={int(s.simulated)} "
            f"AND event_type IN {VEHICLE} AND ts>=? AND ts<?{only}",
            (*self.names[s.key], sort_key(format_ts(s.expected.spans[0][0])), sort_key(format_ts(s.history.began)),
             *names)).fetchone()
        return [first[:10], last[:10]] if first else None

    def _vehicles(self, s: _Sensor) -> tuple[Spans, Spans]:
        could, could_not = s.history.when(lambda setup: setup["vehicle_events"])
        if days := self._vehicle_days(s):
            first, last = (parse_ts(f"{day}T00:00:00Z") for day in days)
            says = (s.history.first or {}).get("vehicle_events")
            end = s.history.began if says else min(last + DAY, s.history.began)
            could = Spans([*could.spans, *([(first, end)] if first < end else [])])
        return could, could_not

    def _tells_others(self, s: _Sensor) -> list[Span]:
        """When it could tell people, animals or packages, though no vehicles. A camera says only whether it can tell
        vehicles, so this shows in what it sent under the same adapter and version, before the next change. An older
        node that says nothing of vehicles proves nothing for later."""
        if s.key not in self.names:
            return []
        only, names = _in_zones(self.scope.viewer_zones) if self.viewer else ("", ())
        setups = [s.history.present, *(c[2]["was"] for c in s.history.changes)]
        return [(a, b) for made in {(x["adapter"], x["version"]) for x in setups if x}
                for a, b in s.history.when(lambda x, made=made: x["vehicle_events"] is False and made == (
                    x["adapter"], x["version"]))[0].spans if self.core.db.execute(
            f"SELECT 1 FROM events WHERE node_id=? AND sensor_id=? AND synthetic={int(s.simulated)} "
            f"AND event_type IN {OTHER_KINDS} AND ts>=? AND ts<?{only} LIMIT 1",
            (*self.names[s.key], sort_key(format_ts(a)), sort_key(format_ts(b)), *names)).fetchone()]

    def _history(self, key: Key, entry: dict) -> _History:
        records = self._once(("setups",), lambda: cameras.setups(self.core, FIRST))
        return self._once(("history", key), lambda: _History(
            entry, records[key][0] if key in records else [], self._pruned_to()))

    def _asked(self, zone: str | None) -> bool:
        """Whether this is about some places only: one of that name, or any line."""
        return zone is not None or self.what == "line"

    def _unnamed(self, history: _History | None = None, zone: str | None = None) -> str:
        """The reason for time in which a camera did not name what is asked about. A filter by a name alone can mean
        either: it is a line if this camera only ever had a line of that name."""
        line = self.what == "line" or (self.what is None and zone is not None and history is not None
                                       and bool(history.when(lambda s: zone in cameras.places(s, "line"))[0].spans)
                                       and not history.when(lambda s: zone in cameras.places(s, "zone"))[0].spans)
        return "line_not_reported" if line else "zone_not_reported"

    def _names_zone(self, history: _History, zone: str | None) -> Spans:
        """When the camera had this zone or line (None: any line)."""
        def test(setup: dict) -> bool:
            there = cameras.places(setup, self.what)
            return bool(there) if zone is None else zone in there
        return history.when(test)[0]

    def _lines_shown(self) -> set[tuple[str, str, str]]:
        """Of what a viewer is shown, the lines."""
        return set(self.scope.viewer_zones or ()) & self._once(("lines",), lambda: cameras.line_names(self.core))

    def _shows(self, zone: str | None) -> set[Key]:
        """The cameras that show a viewer this zone or line (None: any line)."""
        places = self.scope.viewer_zones or ()
        if self.limited and self.what is not None:
            places = [place for place in places if self._was(place, self.what)]
        elif self.what is not None:
            lines = self._lines_shown()
            places = [place for place in places if (place in lines) == (self.what == "line")]
        return {named(n, s) for n, s, z in places if zone in (None, z)}

    def _may_cover(self, key: Key, entry: dict | None, zone: str | None) -> bool:
        """Whether this camera has, or once had, this zone or line (None: any), or never said which it has. For a
        viewer: whether they are shown this zone of it, since only what was counted there is in their figures. Nothing
        else decides, or the answer would tell of a masked zone or of a report they may not read."""
        if not self._asked(zone) or entry is None:
            return True
        zone = redact(zone)[:64] if zone is not None else None
        if self.viewer:
            return key in self._shows(zone)
        if not entry["described"]:
            return True
        return bool(self._names_zone(self._history(key, entry), zone).spans)

    def _of_zone(self, name: str) -> tuple[list[SiteStretch], Spans, list[Note]]:
        """The total of one zone, what its cameras may hold back, and the notes about their view. Which simulated
        cameras stand in differs from zone to zone."""
        def may_stand_in(e: dict) -> bool:
            key = e["node"], e["sensor"]
            if not e["simulated"] or not self._named_by_filter(key) or not self._may_cover(key, e, name):
                return False
            return any(a < b for a, b in self._expected_in(e).clipped(self.since, self.until))

        if self.scope.synthetic is None and any(map(may_stand_in, (self.listed or {"cameras": []})["cameras"])):
            one = _Reader(self.core, self.since, self.until, self.now, replace(self.scope, zone=name),
                          self.shared).read()
            return one.site, one.pending, one.notes
        site, parts = self._site(name)
        # if no camera names it, any may have sent what was counted there
        return site, self._pending(self.found[key] for key in parts or self.found), self._noted(parts)

    def _of_line(self, name: str) -> tuple[list[SiteStretch], Spans, list[Note]]:
        """Another question than that of a zone: other events are counted, so other deletions and refusals matter."""
        one = _Reader(self.core, self.since, self.until, self.now, replace(self.scope, types=CROSSED, zone=name),
                      self.shared).read()
        return one.site, one.pending, one.notes

    def _pending(self, sensors: Iterable[_Sensor]) -> Spans:
        return Spans(x for s in sensors for x in self._unsettled(s))

    # -- what they said of their view ------------------------------------------------------------------------
    def _views(self, key: Key) -> list[ViewReport]:
        """Its reports, and between them each time that another prepared camera was chosen (ADR-0031): what was said
        of the former one ends there."""
        s = self.found[key]

        def read() -> list[ViewReport]:
            if key not in self.names:
                return []
            swaps = [ViewReport(at, SWAPPED, timedelta(0)) for _, at, new in s.history.changes
                     if new["was"].get(cameras.CHOICE) != new.get(cameras.CHOICE)] if s.history else []
            return swaps + self.core.view_reports(
                *self.names[key], self.since - (SPEAKS if self.viewer else MOVED_AGO), self.until + REACHES,
                synthetic=s.simulated)
        return self._once(("views", key, s.simulated, s.history is None), read)

    def _noted(self, parts: dict[Key, list[Stretch]]) -> list[Note]:
        """Only of time that was watched. A viewer is told of the cameras that show them a zone, and of no other: that
        another one is there, or that something was in front of it, is not theirs to know."""
        if self.viewer:
            shown = {named(n, s) for n, s, _ in self.scope.viewer_zones}
            parts = {key: stretches for key, stretches in parts.items() if key in shown}
        return _notes((key, what, a, b) for key, stretches in parts.items() if (views := self._views(key))
                      for what, spans in noted(views + self._begun(key, views), Spans(
                          (s.start, s.end) for s in stretches if s.some)).items()
                      for a, b in spans)

    def _begun(self, key: Key, views: list[ViewReport]) -> list[ViewReport]:
        """A sensor that was started, or was put in the place of another one, has learned nothing yet: what was said
        before does not go on."""
        if all(r.view not in NOTED for r in views):
            return []
        s = self.found[key]
        before = self._once(("starts", key, s.simulated), lambda: self.core.starts(
            *self.names[key], self.since - SPEAKS, self.since, synthetic=s.simulated))
        return [ViewReport(at, BEGUN, timedelta(0)) for at in {*before, *(r.stamp for r in s.reports if r.started)}]

    def _views_taken(self, s: _Sensor) -> Iterable[tuple[datetime, datetime]]:
        """(when, the last report before) of each time that a camera which had been moved or blocked took the view it
        had as the right one: a person said so, or the node was started again. After "blocked" too: one that is still
        covered, or turned to the sky, may take that as right."""
        views = self._views(s.key)
        # an hour apart, so this goes back for days in which it was dark or learning
        told = sorted((r for r in views if r.view in ("ok", "blocked", "moved", "other_view", SWAPPED)),
                      key=lambda r: (r.stamp, r.view != SWAPPED))
        stamps = [r.stamp for r in told]
        for r in views:
            if not (r.learned and self.since <= r.stamp < self.until) or any(
                    t.reason == "clock" and t.start <= r.stamp < t.end for t in s.said):
                continue
            i = bisect_left(stamps, r.stamp)
            last = told[i - 1] if i else None
            if last and last.view not in ("ok", SWAPPED) and r.stamp - last.stamp <= MOVED_AGO:
                yield r.stamp, last.stamp

    # -- one sensor, one zone or all ------------------------------------------------------------------------
    def _stretches(self, s: _Sensor, zone: str | None) -> list[Stretch]:
        out = s.said
        if s.can:
            could, could_not = s.can
            out = _say(out, could_not, NOT_WATCHED, "motion_only", lambda why: why in (None, "not_heard"))
            out = _say(out, _rest(could, could_not), UNKNOWN, "not_recorded", lambda why: why is None)
        if self._asked(zone) and s.history and not self.viewer:
            before = Spans([(FIRST, s.history.began)])
            out = _say(out, before, UNKNOWN, "not_recorded", lambda why: why is None)
            out = _say(out, _rest(before, self._names_zone(s.history, zone)), UNKNOWN, self._unnamed(s.history, zone),
                       lambda why: why not in STRONG)
        elif self.limited and (self._asked(zone) or self.what == "zone") and self.what:
            out = _say(out, _rest(self._had(s.key, zone)), UNKNOWN, self._unnamed(),
                       lambda why: why not in STRONG)
        if s.entry and s.entry["kind"] == "unknown":  # it may be no camera at all
            out = lay_over(out, Spans([(FIRST, LAST)]), "not_recorded")
        ended = self.log.ended.get(s.key, [])
        days = [parse_ts(f"{day}T00:00:00Z") for day in self.log.refused.get(s.key, ())]
        out = lay_over(out, Spans([*ended, *(late for span in ended for late in s.received_in(*span)),
                                   *((day, day + DAY) for day in days)]), "refused")
        deletions = self._log_of(self._types_of(s, maybe=True))
        out = lay_over(out, s.lay_known(deletions, zone, self.what, self.scope.viewer_zones), "deleted")
        # what was sent just before the oldest report may have expired a moment ago
        expired, first = s.known_from, s.around(s.known_from)[1]
        if first and first - expired <= GAP:
            expired = first
        out = lay_over(out, Spans([(FIRST, expired)]), "expired")
        if s.hidden:
            out = lay_over(out, Spans([(FIRST, LAST)]), "not_shown")
        if s.key in self.unsure:  # its reports do not show that anything counted was watched, only what may be missing
            out = [t for t in out if t.reason not in (None, "expired")]
        if self.viewer:
            out = [t if t.reason in (None, *FOR_VIEWERS) else t._replace(reason="other") for t in out]
        return joined(_within(out, s.expected))

    def _site(self, zone: str | None) -> tuple[list[SiteStretch], dict[Key, list[Stretch]]]:
        there = self.found
        asked = self._asked(zone)
        if asked and self.viewer:
            shown = self._shows(zone)
            there = {key: s for key, s in there.items() if key in shown}
        elif asked:
            there = {key: s for key, s in there.items()
                     if s.history is None or self._names_zone(s.history, zone).spans}
        parts = {key: self._stretches(s, zone) for key, s in there.items()}
        if asked and (not self.viewer or self.limited and self.what):
            # a camera that no longer names the zone is missing only while no other one does
            has = {key: Spans(x for a, b in (self._had(key, zone) if self.viewer else self._names_zone(
                s.history, zone)).spans for x in s.expected.clipped(a, b)) for key, s in there.items() if s.history}
            for key, mine in has.items():
                others = Spans(x for other, spans in has.items() if other != key for x in spans.spans)
                unnamed = _rest(mine, Spans([(FIRST, there[key].history.began)]))
                away = Spans(x for a, b in others.spans for x in unnamed.clipped(a, b))
                parts[key] = _within(parts[key], _rest(away))
        elif self.limited and self.what == "zone":  # the total, too, is of the time in which it could miss a visit
            parts = {key: _within(stretches, _rest(self._never_any(key))) for key, stretches in parts.items()}
        parts = {key: stretches for key, stretches in parts.items() if stretches}
        layers: dict[Key | None, Sequence[Stretch]] = dict(parts)
        doubtful = Spans(x for key in parts for a, b in self._either(key).spans for x in there[key].expected.clipped(
            a, b)) if self.limited and self.what == "zone" and not asked else Spans()
        unseen, whole = self._not_shown(zone), Stretch(self.since, self.until, UNKNOWN, "place_not_shown")
        blank = _within([whole], unseen)
        if self.of_cameras and (self.listed is None or self.listed["full"]):
            # there may be cameras that are not on the list
            doubtful = Spans([(FIRST, LAST)])
        blank += _within([whole._replace(reason="other" if self.viewer else "not_recorded")],
                         _rest(unseen, _rest(doubtful)))
        if blank:
            layers[None] = lay_over(sorted(blank), Spans([(FIRST, self.known_from)]), "expired")
        site = combine(layers, self.since, self.until)
        if unseen.spans:  # whatever the others watched, a count of 0 says nothing
            site = joined(s._replace(some=s.some and not unseen.hits(s.start, s.end)) for s in site)
        # without a camera, what expired is no less gone
        site = [part for s in site for part in ([
            s._replace(start=a, end=b, missing=((None, UNKNOWN, why),))
            for a, b, why in ((s.start, min(s.end, self.known_from), "expired"),
                              (max(s.start, self.known_from), s.end, "no_camera")) if a < b]
            if s.missing == ((None, UNKNOWN, "no_camera"),) else [s])]
        return site, parts

    # -- all of it ------------------------------------------------------------------------------------------
    def read(self) -> Coverage:
        self.health_from, _ = self._stored_from(("sensor.health",))
        self.known_from, exact = self._stored_from(LISTED if self.whole else self.scope.types)
        self.log = self._log_of(self.scope.types)
        self._once(("dropped", self.scope.types, self.viewer),
                   lambda: _dropped(self.core, self.counted, self.since, self.log.refused))
        wanted = self._expected()
        for key, (entry, simulated, expected) in sorted(wanted.items()):
            if not any(a < b for a, b in expected.clipped(self.since, self.until)):
                continue
            s = self.found[key] = self._sensor(key, entry, simulated, expected)
            s.known_from, s.counted_from = self._stored_from(self._types_of(s, maybe=False))
            if entry:
                s.history = self._history(key, entry)
                if any(t.startswith(DETECTED) for t in self.scope.types):
                    s.can = self._vehicles(s)
                    # where no vehicle is asked for, a camera that has told other kinds can tell what is
                    others = self.scope.any_kind or not any(
                        t.startswith("vision.vehicle") for t in self.scope.types)
                    if others and s.can[1].spans and (told := self._tells_others(s)):
                        could, could_not = s.can
                        s.can = Spans([*could.spans, *told]), _rest(_rest(could_not), Spans(told))
                        self.no_vehicles = self.no_vehicles or self.scope.any_kind
        zone = redact(self.scope.zone)[:64] if self.scope.zone is not None else None
        site, parts = self._site(zone)
        there = {key: self.found[key] for key in parts}
        setups = [setup for s in self.found.values() if s.history for setup in (
            s.history.present, *(c[2]["was"] for c in s.history.changes)) if setup]
        names = None if self.viewer else tuple(sorted({z for setup in setups for z in setup["zones"]}))
        shown = {place for place in self.scope.viewer_zones or () if named(*place[:2]) in there}
        lines = self._lines_shown() if self.viewer else set()
        if self.limited:  # `there` is without a camera of which it has only lines
            lined = {p[2] for p in self.scope.viewer_zones if self._was(p, "line")
                     and self._named_by_filter(named(*p[:2]))}
            lines = {p for p in lines if not self._was(p, "zone")}  # one that was a zone in this time is in both lists
        elif self.viewer:
            lined = {z for *_, z in shown & lines}
        else:
            lined = {z for x in setups for z in x.get(cameras.LINES, {})}
        cut = [s for s in there.values() if any(
            a < b for a, b in s.expected.clipped(self.since, min(s.known_from, self.until)))]
        known = max([self.known_from, *(s.known_from for s in cut)])
        exact = max([self.since, exact, *(s.counted_from for s in cut)])
        return Coverage(
            self.since, self.until, self.now, site, parts, self._changes(there, zone), self._losses(there),
            known if known > self.since else None, exact,
            self._changes_from(there),
            any(map(self._unsettled, there.values())),
            tuple(sorted({z for *_, z in shown - lines})) if names is None else names, tuple(sorted(lined)), names,
            cache(self._of_zone), cache(self._of_line), self._pending(there.values()), self._noted(parts),
            lines_now=frozenset() if self.viewer else frozenset(
                line for s in self.found.values() if s.history and s.history.present
                for line in s.history.present.get(cameras.LINES, {})),
            no_vehicles=self.no_vehicles, not_shown=self._not_shown(None),
            zoned=Spans(s for p in self.scope.viewer_zones if not self._is_contact(p)
                        for s in _rest(self._never(p, "zone")).spans) if self.limited and self._of_visits() else None)

    def _unsettled(self, s: _Sensor) -> list[Span]:
        """The time at the end of the period of which the node may still hold reports back."""
        last = s.stamps[bisect_right(s.stamps, self.now) - 1] if s.stamps and s.stamps[0] <= self.now else FIRST
        return [] if s.hidden or self.now - last <= GAP else [
            (a, b) for a, b in s.expected.clipped(max(last, self.since), self.until) if a < b]

    def _changes_from(self, there: dict[Key, _Sensor]) -> datetime | None:
        late = [s.history.began for s in there.values() if s.history
                and s.history.began > max(self.since, s.expected.spans[0][0])]
        return min(max(late), self.until) if late and not self.viewer else None

    def _losses(self, there: dict[Key, _Sensor]) -> list[dict[str, Any]]:
        nodes = {node for node, _ in there}
        return [] if self.viewer else [{"node_id": x["node"], "lost": x["lost"], "damaged": x["damaged"]}
                                       for x in storagewatch.recent_losses(self.core, self.now)
                                       if redact(x["node"])[:64] in nodes]

    def _changes(self, there: dict[Key, _Sensor], zone: str | None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []

        def add(s: _Sensor, at: str, what: str, after: str | None = None, name: str | None = None) -> None:
            if self.since <= parse_ts(at) < self.until and (zone is None or name in (None, zone)):
                out.append({"at": at, "after": after, "node_id": s.key[0], "sensor_id": s.key[1], "what": what,
                            "zone": name})

        for s in there.values():
            for i, (start, end) in enumerate(self._expected_in(s.entry).spans if s.entry else ()):
                add(s, format_ts(start), "returned" if i else "first_report")
                if end < LAST:
                    add(s, format_ts(end), "removed")
            for stamp, before in self._views_taken(s) if s.entry and not self.viewer else ():
                add(s, format_ts(stamp), "view_taken", format_ts(before))
            for _, _, new in s.history.changes if s.history and not self.viewer else ():
                was, when = new["was"], (new["at"], new["after"])
                if any(was[k] != new[k] for k in ("vision_events", "vehicle_events")):
                    add(s, when[0], "detector", when[1])
                if any(was[k] != new[k] for k in ("adapter", "version")):
                    add(s, when[0], "software", when[1])
                if was.get(cameras.CHOICE) != new.get(cameras.CHOICE):
                    add(s, when[0], "choice", when[1])
                elif (was.get(cameras.SETTINGS) and new.get(cameras.SETTINGS)  # one that begins to say it has not
                      and was[cameras.SETTINGS] != new[cameras.SETTINGS]):
                    add(s, when[0], "detector_settings", when[1])
                for what, old, now in (("zone", was["zones"], new["zones"]),
                                       ("line", was.get(cameras.LINES, {}), new.get(cameras.LINES, {}))):
                    if zone is not None and self.what not in (None, what):
                        continue  # the other camera's
                    for name in sorted({*old, *now}):
                        if name not in old:
                            add(s, when[0], f"{what}_added", when[1], name)
                        elif name not in now:
                            add(s, when[0], f"{what}_not_reported", when[1], name)
                        elif old[name] != now[name]:
                            add(s, when[0], f"{what}_shape", when[1], name)
        if not self.viewer and any(t.startswith("rf.") for t in self.scope.types):
            for s in there.values():
                for at, after, what in self._radio_changes(s) if s.entry is None else ():
                    add(s, at, what, after)
        return sorted(out, key=lambda c: (parse_ts(c["at"]), c["node_id"], c["sensor_id"], c["what"]), reverse=True)

    def _radio_changes(self, s: _Sensor) -> list[tuple[str, str, str]]:
        """(since when, after when, what) of a radio. It is on no list, so this goes by the descriptions that are still
        stored, and ends with their retention."""
        def find() -> list[tuple[str, str, str]]:
            out, was, before = [], None, ""
            radio = "rf" in (self._sends(s.key) or ())  # other sensors describe themselves too: theirs are not these
            rows = self.core.db.execute(
                "SELECT ts, body FROM events WHERE node_id=? AND sensor_id=? AND event_type='sensor.adapter' "
                f"AND synthetic={int(s.simulated)}", self.names[s.key]).fetchall()
            for ts, body in sorted(rows, key=lambda r: parse_ts(r[0])):
                if parse_ts(ts) > self.now + cameras.LIVE:
                    continue  # a wrong clock
                new = conforming("sensor.adapter", json.loads(body)["metadata"])
                if was and (radio or ADAPTERS.get(new["adapter"]) == "rf"):
                    if was["settings"] and new["settings"] and was["settings"] != new["settings"]:
                        out.append((ts, before, "radio_settings"))
                    if (was["adapter"], was["version"]) != (new["adapter"], new["version"]):
                        out.append((ts, before, "radio_software"))
                was, before = new, ts
            return out
        return self._once(("radio", s.key, s.simulated), find) if s.key in self.names else []
