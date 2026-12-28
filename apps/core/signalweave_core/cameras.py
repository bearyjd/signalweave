"""Which cameras a site has, and what each could see when (ADR-0029).

Everything a camera sends expires, so a camera that died long ago would drop out of the figures and a 0 would read as a
quiet street. Core therefore keeps a list that does not expire (`KEY`, a row of `settings`): a camera is expected from
its first report until an admin says that it was removed, or its node is forgotten. A sensor whose kind cannot be told
is listed as "unknown", because it may be a camera.

`update` also compares what each camera says of itself (`sensor.adapter`, `sensor.zones` and `sensor.lines`, sent
together every hour)
with what it said before, and writes each difference to the audit log as `sensor.setup`. The list and the records hold
names, versions and a short hash of each zone's shape: never a shape. A zone that is no longer reported may be masked,
renamed or gone; core is not told which, and does not guess.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from signalweave_events import format_ts, parse_ts
from signalweave_events.commands import INSTALLED
from signalweave_events.privacy import conforming, redact
from signalweave_sdk import seconds_since

KEY = "cameras"  # row of `settings`: {"full": bool, "cameras": [entry, ...]}, see `_new`
MAX_CAMERAS = 500
LIVE = timedelta(minutes=5)  # a report that core received this close to its stamp was not kept back, unless by chance
SETTLED_S = 60  # a description is several events: this long after the last one, no more are expected
ALONE_S = 3600  # and with nothing later from the camera, this long: it describes itself each hour, so it is silent now
HEARD_S = 900  # heard this recently, a camera is still there (as `Thresholds.stale_after_s`)
ZONES_DAYS = 7  # what a sensor last said of its zones counts for this long, or as long as short-term data is kept
# what is said of a sensor or a node, and is no reading (which of these outlive a consent: `service.OPERATING_TYPES`)
OPERATING = ("sensor.health", "sensor.adapter", "sensor.zones", "sensor.lines", "sensor.option", "sensor.view",
             "node.status", "node.command", "node.software")
# never for a viewer
OPERATOR_TYPES = ("presence.", "sensor.zones", "sensor.lines", "sensor.adapter", "sensor.option", "sensor.view",
                  "node.command", "node.status", "node.software",
                  "rf.sweep")  # that somebody is searching for a transmitter is not for viewers
SAYS = ("adapter", "version", "vision_events", "vehicle_events", "zones")
CHOICE = "choice"  # the prepared one that is chosen (ADR-0031); without it, what is installed
SETTINGS = "settings"  # the name of its detector settings; without it, the node does not say
LINES = "lines"  # as `zones`, for the lines that it counts at (ADR-0038); without it, there is none


class StillThere(Exception):
    """A camera that was heard recently cannot be marked as removed."""


def named(node: str, sensor: str) -> tuple[str, str]:
    """As the audit log names them, because this outlives the sensor's events."""
    return redact(node)[:64], redact(sensor)[:64]


# -- the row ------------------------------------------------------------------------------------------
def load(core: Any) -> dict[str, Any] | None:
    """The list, or None if core has not made it yet. An entry: `node`, `sensor`, `kind` ("camera" or "unknown"),
    `simulated`, `expected` (stretches [from, to], the last `to` is None while it is expected), `forgotten` (its node
    is), `away` (the stretches [from, to] in which its node was forgotten and after which it came back),
    `vehicles_before` (first and last UTC day of the vehicle events that were stored when it was listed, or None),
    `described` and `taken` (stamps of the first and the last description that were read) and `setup` (None before the
    first description, else `SAYS`, perhaps `CHOICE`, `SETTINGS` and `LINES`, and `since`, the stamp of the first
    description that said so)."""
    row = core.db.execute("SELECT value FROM settings WHERE key=?", (KEY,)).fetchone()
    return json.loads(row[0]) if row else None


def _put(core: Any, state: dict[str, Any]) -> None:
    core.db.execute(core.storage.upsert_setting_sql, (KEY, json.dumps(state, sort_keys=True)))


def _end(entry: dict, at: datetime) -> None:
    last = entry["expected"][-1]
    if last[1] is None:
        last[1] = format_ts(max(at, parse_ts(last[0])))


def _expect(entry: dict, at: datetime) -> None:
    """Expected again from `at` on."""
    if ended := entry["expected"][-1][1]:
        entry["expected"].append([format_ts(max(at, parse_ts(ended))), None])


def _forget(entry: dict, at: datetime) -> None:
    _end(entry, at)
    entry["forgotten"] = True


def _return(entry: dict, at: datetime) -> None:
    if ended := entry["expected"][-1][1]:
        _expect(entry, at)
        entry["away"].append([ended, entry["expected"][-1][0]])
    entry["forgotten"] = False


# -- what the events say ------------------------------------------------------------------------------
_HEALTH = "FROM events WHERE node_id=? AND sensor_id=? AND event_type='sensor.health'"


def _when(simulated: bool) -> str:
    """SQL: when a report was made, to the second. A stamp ahead of the receipt is a wrong clock, except that of a
    simulated sensor, whose clock runs fast on purpose."""
    stamp = "substr(ts, 1, 19)"
    return stamp if simulated else (f"CASE WHEN {stamp}<substr(received_at, 1, 19) THEN {stamp} "
                                    "ELSE substr(received_at, 1, 19) END")


def _on(core: Any, entry: dict) -> str:
    """SQL to append: only its own reports, not those of a simulator under its name, that do not say the sensor is
    switched off. The node sends those for as long as it is, so they do not show that a camera is there."""
    return (f" AND synthetic={int(entry['simulated'])} "
            f"AND COALESCE({core.storage.jtext('body', 'metadata.state')}, '')!='disabled'")


def _made(stamp: datetime, came: datetime, simulated: bool) -> datetime | None:
    """The stamp of a report if it can be believed by itself: it came live."""
    return stamp if simulated or abs(came - stamp) <= LIVE else None


def _hour(came: datetime) -> datetime:
    """In place of a time of receipt, which a viewer must not be told (the list decides what they see)."""
    return came.replace(minute=0, second=0, microsecond=0)


def kind(core: Any, node: str, sensor: str, simulated: bool, only: str = "", names: Sequence[str] = ()) -> str:
    """"camera", "unknown", or "other" if it is certainly none, by its own events and not those of a simulator under its
    name. `only` and `names`: SQL that leaves out the events of which a viewer must not know."""
    mine = f"FROM events WHERE node_id=? AND sensor_id=? AND synthetic={int(simulated)}"
    row = core.db.execute(f"SELECT body {mine} AND event_type='sensor.adapter' ORDER BY rowid DESC LIMIT 1",
                          (node, sensor)).fetchone()
    says = conforming("sensor.adapter", json.loads(row[0])["metadata"])["vision_events"] if row else None
    if says or core.db.execute(f"SELECT 1 {mine} AND event_type>='vision.' AND event_type<'vision/'{only} LIMIT 1",
                               (node, sensor, *names)).fetchone():
        return "camera"
    if says is False:
        return "other"
    if sensor.endswith("-cam"):
        return "camera"
    marks = ", ".join("?" * len(OPERATING))
    other = core.db.execute(f"SELECT 1 {mine} AND event_type NOT IN ({marks}) AND substr(event_type, 1, 7)!='vision.' "
                            f"AND stage!='audit'{only} LIMIT 1",
                            (node, sensor, *OPERATING, *names)).fetchone()
    return "other" if other else "unknown"


def _began(core: Any, node: str, sensor: str, simulated: bool) -> datetime:
    """The first report that came live, else the hour in which core received the first one: its stamp may be from a
    wrong clock."""
    first = None
    for ts, received in core.db.execute(f"SELECT ts, received_at {_HEALTH} AND synthetic=? ORDER BY rowid",
                                        (node, sensor, int(simulated))):
        stamp, came = parse_ts(ts), parse_ts(received)
        if _made(stamp, came, simulated):
            return stamp
        first = first or came
    return _hour(first)


def _vehicle_days(core: Any, node: str, sensor: str, simulated: bool, began: datetime) -> list[str] | None:
    """Days and not times: this outlives the events."""
    first, last = core.db.execute(
        "SELECT MIN(ts), MAX(ts) FROM events WHERE node_id=? AND sensor_id=? AND synthetic=? AND ts>=? AND event_type "
        "IN ('vision.vehicle.entered', 'vision.vehicle.exited')",
        (node, sensor, int(simulated), format_ts(began)[:10])).fetchone()
    return [first[:10], last[:10]] if first else None


def _new(core: Any, node: str, sensor: str, what: str, forgotten: dict[str, datetime]) -> dict[str, Any]:
    entry = dict(zip(("node", "sensor"), named(node, sensor), strict=True), kind=what)
    _source(core, entry, node, sensor, _simulated(core, node, sensor), forgotten)
    return entry


def undescribed(core: Any, node: str, sensor: str) -> dict[str, Any] | None:
    """The entry of a sensor that never said what it is, by its reports alone, as if it had sent nothing else."""
    if not core.db.execute(f"SELECT 1 {_HEALTH} LIMIT 1", (node, sensor)).fetchone():
        return None
    return _new(core, node, sensor, "unknown", {})


def _simulated(core: Any, node: str, sensor: str) -> bool:
    return not core.db.execute(f"SELECT 1 {_HEALTH} AND synthetic=0 LIMIT 1", (node, sensor)).fetchone()


def _source(core: Any, entry: dict, node: str, sensor: str, simulated: bool, forgotten: dict[str, datetime]) -> None:
    """A sensor that is new, or that went from a simulated adapter to a real one and kept its name: what the simulated
    one did or said of itself says nothing about it. Never the other way round: a simulator under the name of a real
    camera must not hide that the real one is missing."""
    began = _began(core, node, sensor, simulated)
    entry.update(simulated=simulated, expected=[[format_ts(began), None]], away=[], forgotten=False,
                 vehicles_before=_vehicle_days(core, node, sensor, simulated, began), described=None, taken=None,
                 setup=None)
    if entry["node"] in forgotten:
        _forget(entry, forgotten[entry["node"]])


# -- what a camera says of itself ---------------------------------------------------------------------
def shape_hash(zone: str, polygons: list[list[float]]) -> str:
    """Tells one shape of a zone from another, and cannot be turned back into it."""
    return hashlib.sha256(json.dumps([zone, sorted([float(v) for v in p] for p in polygons)]).encode()).hexdigest()[:12]


def line_hash(line: str, points: list[float]) -> str:
    """The same for a line, whose points have an order: turned round, its "in" is the other side."""
    return hashlib.sha256(json.dumps([line, [float(v) for v in points]]).encode()).hexdigest()[:12]


def places(setup: dict[str, Any], what: str | None = None) -> dict[str, str]:
    """The zones of a setup (`what` "zone"), its lines ("line") or both, whose names are never the same on one camera.
    On two cameras they may be."""
    return {**(setup["zones"] if what != "line" else {}), **(setup.get(LINES, {}) if what != "zone" else {})}


def place_names(core: Any) -> dict[tuple[str, str, str], bool]:
    """(node, sensor, name) of every zone and line that a camera reported -> whether it was a line the last time."""
    return {(node, sensor, name): line > zone for node, sensor, name, line, zone in core.db.execute(
        "SELECT node_id, sensor_id, zone, MAX(CASE WHEN event_type='sensor.lines' THEN rowid ELSE 0 END), "
        "MAX(CASE WHEN event_type='sensor.zones' THEN rowid ELSE 0 END) FROM events WHERE event_type IN "
        "('sensor.lines', 'sensor.zones') AND zone IS NOT NULL GROUP BY node_id, sensor_id, zone")}


def line_names(core: Any) -> set[tuple[str, str, str]]:
    """(node, sensor, name) of what was a line when it was last reported, and not a zone."""
    return {place for place, line in place_names(core).items() if line}


def _descriptions(core: Any, entry: dict, node: str, sensor: str, now: datetime, gone: int) -> list[tuple[str, dict]]:
    """(stamp, what it says) of the complete descriptions since the last one that was read, in order of arrival.

    A description is every event with one stamp. The node sends in order, so it is complete once a health report that
    this camera made later has come, or its next description: while it fails it sends no health. No other
    report counts: what is on the list shows in the answers to who may know of this camera and of no other. If it says
    nothing more, core's clock alone decides, after `ALONE_S`. `SETTLED_S` is for a part that core put off. One that is
    stamped before the last, or ahead of its receipt, is not read; nor is one that may have lost a part to a deletion,
    up to arrival number `gone`: it would name fewer zones. Nor is one that names fewer lines or zones than it says
    there are."""
    simulated, since = entry["simulated"], entry["taken"] or ""
    if since and not simulated and parse_ts(since) > now:  # core's clock was ahead: do not wait until it catches up
        since = format_ts(now)
    groups: dict[str, list[tuple]] = {}
    for row in core.db.execute("SELECT ts, rowid, received_at, event_type, zone, body FROM events WHERE node_id=? AND "
                               "sensor_id=? AND synthetic=? AND ts>=? AND event_type IN ('sensor.adapter', "
                               "'sensor.zones', 'sensor.lines', 'sensor.option') ORDER BY rowid",
                               (node, sensor, int(simulated), since[:19])).fetchall():
        groups.setdefault(row[0], []).append(row)
    out = []
    for ts, rows in groups.items():
        stamp = parse_ts(ts)
        if since and stamp <= parse_ts(since):
            continue
        if rows[0][1] <= gone or not simulated and stamp > min(parse_ts(rows[0][2]), now) + LIVE:
            continue
        waited = seconds_since(now, parse_ts(rows[-1][2]))
        if waited < SETTLED_S or waited < ALONE_S and not core.db.execute(
                "SELECT 1 FROM events WHERE event_type IN ('sensor.health', 'sensor.adapter') AND ts>? "
                "AND node_id=? AND sensor_id=? AND synthetic=? "
                "AND substr(received_at, 1, 19)>=? LIMIT 1",
                (ts, node, sensor, int(simulated), rows[0][2][:19])).fetchone():
            break  # a later look takes it, and those after it
        said, polygons, choice, lines, count, zones = None, {}, {}, {}, 0, 0
        for *_, kind, zone, body in rows:
            meta = conforming(kind, json.loads(body)["metadata"])
            if kind == "sensor.adapter":
                said = {key: meta[key] for key in SAYS[:-1]}
                said |= {SETTINGS: meta[SETTINGS]} if meta[SETTINGS] else {}
            elif kind == "sensor.option":
                if meta["chosen"] and meta["option"] not in (None, INSTALLED):
                    choice = {CHOICE: meta["option"]}
            elif kind == "sensor.lines":
                if zone and meta["points"]:
                    lines[redact(zone)[:64]] = line_hash(redact(zone)[:64], meta["points"])
                count, zones = max(count, meta["count"] or 0), max(zones, meta["zones"] or 0)
            elif zone and meta["polygon"]:
                polygons.setdefault(redact(zone)[:64], []).append(meta["polygon"])
        if said and len(lines) >= count and len(polygons) >= zones:  # the node sends them first: a part is missing
            since = format_ts(stamp)
            out.append((since, {**said, **choice, "zones": {z: shape_hash(z, p) for z, p in sorted(polygons.items())},
                                **({LINES: dict(sorted(lines.items()))} if lines else {})}))
    return out


def _take(core: Any, entry: dict, stamp: str, said: dict, now: datetime) -> None:
    kept = (*SAYS, CHOICE, SETTINGS, LINES)
    was = entry["setup"] and {key: entry["setup"][key] for key in kept if key in entry["setup"]}
    if was is None:
        entry["described"] = stamp  # a starting point, not a change
    elif was != said:
        core._audit_row(now, "sensor.setup", {"node": entry["node"], "sensor": entry["sensor"], "at": stamp,
                                              "after": entry["taken"], **said, "was": was,
                                              **({"simulated": True} if entry["simulated"] else {})})
    if was != said:
        entry["setup"] = {**said, "since": stamp}
    entry["taken"] = stamp
    # the name went to a sensor that is no camera, or back to a camera: it still reports, so no admin could end it
    if said["vision_events"] is False:
        _end(entry, parse_ts(stamp))
    elif was and was["vision_events"] is False and entry["expected"][-1][1] and not entry["forgotten"]:
        _expect(entry, parse_ts(stamp))


# -- what core does -----------------------------------------------------------------------------------
def update(core: Any, now: datetime) -> None:
    """Bring the list up to date and record what changed, in one transaction."""
    with core.db:
        core.storage.begin_write("audit")
        before = load(core)
        state = {"full": False, "cameras": before["cameras"] if before else []}
        old = json.dumps(before, sort_keys=True)
        listed = {(e["node"], e["sensor"]): e for e in state["cameras"]}
        forgotten = {redact(node)[:64]: at for node, at in core.forgotten_since().items()}
        gone, sensors = core.zone_reports_gone(), core._sensors()
        _settle(core, listed, {named(*pair): pair for pair in sensors}, forgotten, now)
        for node, sensor in sensors:
            if not core.db.execute(f"SELECT 1 {_HEALTH} LIMIT 1", (node, sensor)).fetchone():
                continue
            key = named(node, sensor)
            entry = listed.get(key)
            if entry is None or entry["kind"] == "unknown":
                # a real camera stays one, also when its reports were deleted and only a simulator's are left
                simulated = entry["simulated"] if entry and not entry["simulated"] else _simulated(core, node, sensor)
                what = kind(core, node, sensor, simulated)
                if what == "other":
                    listed.pop(key, None)
                    continue
                if entry is None:
                    if len(listed) >= MAX_CAMERAS:
                        state["full"] = True
                        continue
                    entry = listed[key] = _new(core, node, sensor, what, forgotten)
                entry["kind"] = what
            if entry["simulated"] and not _simulated(core, node, sensor):
                _source(core, entry, node, sensor, False, forgotten)
            for stamp, said in _descriptions(core, entry, node, sensor, now, gone(node, sensor) or 0):
                _take(core, entry, stamp, said, now)
            _reopen(core, entry, node, sensor)
        state["cameras"] = [listed[key] for key in sorted(listed)]
        if json.dumps(state, sort_keys=True) != old:
            _put(core, state)


def _reopen(core: Any, entry: dict, node: str, sensor: str) -> None:
    """A removed camera that reports again is expected again, from the first report after its removal."""
    if not entry["expected"][-1][1] or entry["forgotten"] or (entry["setup"] or {}).get("vision_events") is False:
        return
    if again := _again(core, entry, node, sensor):
        _expect(entry, again)


def _again(core: Any, entry: dict, node: str, sensor: str) -> datetime | None:
    """When it first reported after it was no longer expected."""
    ended, when = entry["expected"][-1][1][:19], _when(entry["simulated"])
    row = core.db.execute(f"SELECT ts, received_at {_HEALTH}{_on(core, entry)} AND ts>? AND {when}>? "
                          f"ORDER BY {when} LIMIT 1", (node, sensor, ended, ended)).fetchone()
    if row is None:
        return None
    stamp, came = map(parse_ts, row)
    return _made(stamp, came, entry["simulated"]) or min(stamp, _hour(came))


def _settle(core: Any, listed: dict, names: dict, forgotten: dict[str, datetime], now: datetime) -> None:
    """A node that was forgotten or came back while an older version ran, which did not write that on the list."""
    for key, entry in listed.items():
        if entry["node"] in forgotten:
            if entry["expected"][-1][1] is None:
                _forget(entry, forgotten[entry["node"]])
        elif entry["forgotten"]:
            _return(entry, key in names and _again(core, entry, *names[key]) or now)


def node_forgotten(core: Any, node: str, now: datetime) -> None:
    """Its cameras are no longer expected. In the caller's transaction, which holds the audit lock."""
    _each(core, node, lambda e: e["expected"][-1][1] is None, lambda e: _forget(e, now))


def node_returned(core: Any, node: str, now: datetime) -> None:
    """The cameras that were expected until the node was forgotten are again, from now on. As `node_forgotten`."""
    _each(core, node, lambda e: e["forgotten"], lambda e: _return(e, now))


def _each(core: Any, node: str, which: Any, change: Any) -> None:
    state, name = load(core), redact(node)[:64]
    entries = [e for e in state["cameras"] if e["node"] == name and which(e)] if state else []
    for entry in entries:
        change(entry)
    if entries:
        _put(core, state)


def swapped(core: Any, node: str, sensor: str, since: str, now: datetime) -> bool:
    """Whether something else was in this sensor's place after `since` than at that time: another choice (ADR-0031), or
    a simulated one for a real one. By the descriptions themselves, because the list takes them a minute later.
    One whose choice has not come yet says nothing of it until no more is expected."""
    found: dict[str, tuple[str | None, bool, str]] = {}  # by the stamp: what is chosen, simulated, when the last came
    for ts, kind, simulated, came, body in core.db.execute(
            "SELECT ts, event_type, synthetic, received_at, body FROM events WHERE node_id=? AND sensor_id=? AND ts>=? "
            "AND event_type IN ('sensor.adapter', 'sensor.option') ORDER BY ts, rowid",
            (node, sensor, format_ts(parse_ts(since) - timedelta(hours=2))[:19])):
        name = found[ts][0] if ts in found else None
        if kind == "sensor.option":
            meta = conforming(kind, json.loads(body)["metadata"])
            name = meta["option"] if meta["chosen"] else name
        found[ts] = name, bool(simulated), came
    was: dict[str, tuple[str, bool]] = {}
    last = INSTALLED
    for ts, (name, simulated, came) in found.items():
        if name or seconds_since(now, parse_ts(came)) >= SETTLED_S:
            last = name or INSTALLED
        was[ts] = last, simulated
    before = [what for ts, what in was.items() if parse_ts(ts) <= parse_ts(since)]
    return bool(before) and any(what != before[-1] for ts, what in was.items() if parse_ts(ts) > parse_ts(since))


# -- what an admin does -------------------------------------------------------------------------------
def remove(core: Any, node: str, sensor: str, at: datetime | None, now: datetime, actor: str,
           wall: datetime | None = None) -> datetime:
    """This camera was removed at `at` (default: the stamp of its last report, or if that is ahead, the end of the hour
    in which core received it: a viewer is told, and must not learn a time of receipt), which is returned. KeyError:
    no such camera is expected; StillThere: it was heard within `HEARD_S`; ValueError: `at` is before its last report or
    after now. Earlier gaps stay. `now` is the time base of the receipts; the audit record is stamped `wall` (default
    `now`)."""
    with core.db:
        core.storage.begin_write("audit")
        state = load(core)
        entry = next((e for e in (state or {"cameras": []})["cameras"] if (e["node"], e["sensor"]) == (node, sensor)
                      and e["expected"][-1][1] is None), None)
        if entry is None:
            raise KeyError(sensor)
        last = default = parse_ts(entry["expected"][-1][0]).replace(microsecond=0)
        for pair in [p for p in core._sensors() if named(*p) == (node, sensor)]:
            when, mine = _when(entry["simulated"]), f"{_HEALTH}{_on(core, entry)}"
            row = core.db.execute(f"SELECT {when}, ts, received_at {mine} ORDER BY {when} DESC LIMIT 1",
                                  pair).fetchone()
            if row is None:
                continue
            if (now - parse_ts(core.db.execute(f"SELECT MAX(received_at) {mine}", pair).fetchone()[0])
                    ).total_seconds() <= HEARD_S:
                raise StillThere(sensor)
            made, stamp, came = parse_ts(f"{row[0]}Z"), parse_ts(row[1]).replace(microsecond=0), parse_ts(row[2])
            if not entry["simulated"] and stamp > came + LIVE:
                stamp = min(now, _hour(came - timedelta(microseconds=1)) + timedelta(hours=1))
            last, default = max(last, made), max(default, stamp)
        if at is None:
            at = default
        elif not last <= at <= now:
            raise ValueError("the date must be between the camera's last report and now")
        _end(entry, at)
        _put(core, state)
        core._audit_row(wall or now, "camera.removed", {"by": redact(actor)[:64], "node": node, "sensor": sensor,
                                                        "at": entry["expected"][-1][1]})
    return parse_ts(entry["expected"][-1][1])


# -- for the coverage ---------------------------------------------------------------------------------
def setups(core: Any, since: datetime) -> dict[tuple[str, str], tuple[list[dict[str, Any]], dict[str, Any] | None]]:
    """For each listed (node, sensor): (its `sensor.setup` records with an `at` from `since` on, oldest first, its
    present setup). Each record has the whole setup from `at` on, and in `was` the one up to `after`."""
    entries = {(e["node"], e["sensor"]): e for e in (load(core) or {"cameras": []})["cameras"]}
    out = {key: ([], e["setup"]) for key, e in entries.items()}
    for (detail,) in core.db.execute("SELECT detail FROM audit WHERE kind='sensor.setup' ORDER BY id"):
        d = json.loads(detail)
        key = d["node"], d["sensor"]
        # what a simulator said is no history of the real camera that took its name
        if key in out and entries[key]["simulated"] == d.get("simulated", False) and parse_ts(d["at"]) >= since:
            out[key][0].append(d)
    return out
