"""Reading stored events back: one selection (a time range and filters), paged, counted and exported.

The order is (event time, arrival number), so events with the same timestamp keep one place. A list is read over
several requests while core goes on storing, and an event can arrive late with a time that has already been passed.
So the first page fixes the newest arrival it covers; what arrives later is not slipped in unseen but handed out
after the end, marked `late`, in runs of the same kind. Paging to the end therefore gives every matching event once.

The arrival number is the row number. Deleting the newest rows lets SQLite give their numbers out again, so an event
stored right after such a delete can be missing from a list that was opened before it; opening the list again shows it.
Every function here only reads, in short statements: no read is held open between pages, which would hold up a delete.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any, Callable, Iterator, NamedTuple

from signalweave_events import parse_ts

from .coverage import EVERYTHING, Coverage, Scope, coverage
from .service import CoreService, Places, _only, _without, sort_key

BATCH = 1000  # events read at a time for an export


class EventsDeleted(RuntimeError):
    """Events were deleted while an export was reading them."""

    def __init__(self) -> None:
        super().__init__("events were deleted while they were being exported: export again")


@dataclass(frozen=True)
class Selection:
    """Events with since <= time < until (RFC 3339 UTC) that pass every filter given. `exclude`: event type prefixes
    that are left out whatever the filters say, so that asking for one gives the same as asking for nothing stored.
    `zones`: the only (node, sensor, zone) whose events count, in order, beside those that name no zone; None: all;
    `Places`: those and nothing else."""
    since: str
    until: str
    event_type: str | None = None
    node: str | None = None
    sensor: str | None = None
    zone: str | None = None
    synthetic: bool | None = None
    exclude: tuple[str, ...] = ()
    zones: tuple[tuple[str, str, str], ...] | Places | None = None

    upper_color: str | None = None
    lower_color: str | None = None

    def where(self, after: tuple[str, int] | None = None, newest_first: bool = False, *,
              storage=None) -> tuple[str, list[Any]]:
        """The condition, and what fills it in. `after`: only what follows this (ts, row) in the reading order. It takes
        the place of the bound it tightens: with both, SQLite starts at the looser one and steps over all it has read.

        Core keeps no statistics, so SQLite takes an equality for better than a range of time, and would read and sort
        all that a node ever sent for one day of it. `||''` keeps a column out of the choice of the index: what is left
        is one index that ends in the time, so a query reads only its own time range, in order."""
        lower, upper = ("ts>=?", [sort_key(self.since)]), ("ts<?", [sort_key(self.until)])
        if after and newest_first:
            upper = ("(ts, rowid) < (?, ?)", list(after))
        elif after:
            lower = ("(ts, rowid) > (?, ?)", list(after))
        q, args = f"{lower[0]} AND {upper[0]}", lower[1] + upper[1]
        other, sensor = "||''", ""
        if self.node is None or self.sensor is None:  # there is an index for one sensor of one node
            other, sensor = "", "||''"
        for column, value in ((f"event_type{other}", self.event_type), (f"node_id{sensor}", self.node),
                              (f"sensor_id{sensor}", self.sensor), ("zone||''", self.zone)):
            if value is not None:
                q += f" AND {column}=?"
                args.append(value)
        for key, value in (("upper_color", self.upper_color), ("lower_color", self.lower_color)):
            if value is not None:
                field = storage.jtext("body", "metadata." + key)
                q += " AND event_type IN ('vision.person.detected','vision.person.entered','vision.person.exited')"
                q += f" AND {field}=?"
                args.append(value)
        only, names = _without(self.exclude, self.zones)
        return q + only + _only(self.synthetic), args + names


def watched(c: CoreService, sel: Selection, now: datetime, hours: tzinfo | None = None) -> Coverage:
    """What was watched of the time of a list (ADR-0029): by all sensors, or those the filters leave. Call it within the
    same `c.snapshot()` as the reads it is for. `hours`: as in `Scope`."""
    types = (sel.event_type,) if sel.event_type else EVERYTHING
    if sel.upper_color or sel.lower_color:
        types = ("vision.person.entered", "vision.person.exited", "vision.person.detected")
    return coverage(c, parse_ts(sel.since), parse_ts(sel.until), now, Scope(
        types, others=True, node=sel.node, sensor=sel.sensor, zone=sel.zone, synthetic=sel.synthetic,
        viewer_zones=sel.zones, hours=hours))


class Position(NamedTuple):
    """Where a list continues: arrivals above `low` and up to `high` (None: not fixed yet), after (ts, row)."""
    low: int = -1  # -1 only while the list is being opened: rows start at 1
    high: int | None = None
    ts: str | None = None
    row: int | None = None


class Page(NamedTuple):
    events: list[dict[str, Any]]
    position: Position
    more: bool         # there is more to read now; without it `position` still finds what arrives later
    total: int | None  # matching events when the list was opened: the first page only
    late: bool         # these arrived after the list was opened


def _arrivals(c: CoreService, sel: Selection, above: int) -> tuple[int, int]:
    """How many matching events arrived after row `above`, and the newest arrival among them."""
    q, args = sel.where(storage=c.storage)
    n, newest = c.db.execute(f"SELECT COUNT(*), MAX(rowid) FROM events WHERE {q} AND rowid>?",
                             (*args, above)).fetchone()
    return n, newest if n else max(above, 0)


def _read(c: CoreService, sel: Selection, at: Position, limit: int, newest_first: bool) -> list[tuple]:
    q, args = sel.where(None if at.ts is None else (at.ts, at.row), newest_first, storage=c.storage)
    q += " AND rowid>? AND rowid<=?"
    args += [at.low, at.high]
    way = "DESC" if newest_first else "ASC"
    return c.db.execute(f"SELECT ts, rowid, body FROM events WHERE {q} ORDER BY ts {way}, rowid {way} LIMIT ?",
                        (*args, limit)).fetchall()


def page(c: CoreService, sel: Selection, limit: int, *, newest_first: bool = False,
         position: Position | None = None) -> Page:
    """The first page, or the one after `position`."""
    first, at, total = position is None, position or Position(), None
    if at.high is None:
        n, newest = _arrivals(c, sel, at.low)
        total = n if first else None
        at = at._replace(high=newest)
    late = at.low >= 0
    rows = _read(c, sel, at, limit + 1, newest_first)
    events = [json.loads(body) for _, _, body in rows[:limit]]
    if len(rows) > limit:
        ts, row, _ = rows[limit - 1]
        return Page(events, at._replace(ts=ts, row=row), True, total, late)
    # the end of this run: has anything arrived since it was fixed?
    after = Position(low=at.high)
    return Page(events, after, _arrivals(c, sel, at.high)[0] > 0, total, late)


def _mix(row: int) -> int:
    return (row % 1_000_003) ** 2 % 1_000_003  # as in SQL below: neither a square nor a sum of them overflows


def batches(c: CoreService, sel: Selection, size: int = BATCH, *,
            beside: Callable[[], None] = lambda: None) -> Iterator[list[dict[str, Any]]]:
    """All matching events stored when this starts, oldest first, never more than `size` of them in memory. Raises
    `EventsDeleted` at the end if a deletion or the retention sweep took one of them before it was read. `beside` is
    called when this starts, to read what else is to be of the same state.

    One read transaction for all of it would give every event, but a slow receiver would then hold up the clean-up of
    the journal, and deleted events would stay readable in it and go out in the export for as long. So a loss is found
    and not prevented: the arrival numbers read must add up to those there were at the start. The count alone would not
    tell: SQLite gives the numbers of the newest rows out again once those are deleted (so the newest must still be the
    same event at the end, also if it had been read), and in PostgreSQL an insert that began earlier can appear late
    with a lower number."""
    q, args = sel.where(storage=c.storage)
    with c.snapshot():  # one state for all of it, and closed again before the first event leaves
        beside()
        *want, high = c.db.execute("SELECT COUNT(*), COALESCE(SUM(rowid % 1000000007), 0), COALESCE(SUM("
                                   "(rowid % 1000003) * (rowid % 1000003) % 1000003), 0), MAX(rowid) "
                                   f"FROM events WHERE {q}", args).fetchone()
        newest = high and c.db.execute(f"SELECT node_id, event_id, rowid, received_at FROM events WHERE {q} "
                                       "AND rowid=?", (*args, high)).fetchone()
    if not newest:
        return
    at, got = Position(high=high), [0, 0, 0]
    while True:
        rows = _read(c, sel, at, size, False)
        for _, row, _ in rows:
            got = [got[0] + 1, got[1] + row % 1_000_000_007, got[2] + _mix(row)]
        if rows:
            at = at._replace(ts=rows[-1][0], row=rows[-1][1])
            yield [json.loads(body) for _, _, body in rows]
        if len(rows) < size:
            break
    if got != want or not c.db.execute("SELECT 1 FROM events WHERE node_id=? AND event_id=? AND rowid=? AND "
                                       "received_at=?", tuple(newest)).fetchone():
        raise EventsDeleted


def choices(c: CoreService, sel: Selection) -> dict[str, list]:
    """What a range holds to filter by: event types with their counts, zones, nodes and sensors. Only from events the
    selection may see: a sensor that sent nothing but excluded types is not named, and nothing excluded is counted."""
    q, args = sel.where(storage=c.storage)
    rows = c.db.execute(f"SELECT event_type, node_id, sensor_id, zone, COUNT(*) FROM events WHERE {q} "
                        "GROUP BY event_type, node_id, sensor_id, zone", args).fetchall()
    types: dict[str, int] = {}
    for kind, _, _, _, n in rows:
        types[kind] = types.get(kind, 0) + n
    return {"types": [{"name": k, "count": n} for k, n in sorted(types.items())],
            "zones": sorted({r[3] for r in rows if r[3]}), "nodes": sorted({r[1] for r in rows}),
            "sensors": sorted({r[2] for r in rows})}
