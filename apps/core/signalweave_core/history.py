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
from typing import Any, Iterator, NamedTuple

from .service import CoreService, _only, sort_key

BATCH = 1000  # events read at a time for an export


@dataclass(frozen=True)
class Selection:
    """Events with since <= time < until (RFC 3339 UTC) that pass every filter given. `exclude`: event type prefixes
    that are left out whatever the filters say, so that asking for one gives the same as asking for nothing stored."""
    since: str
    until: str
    event_type: str | None = None
    node: str | None = None
    sensor: str | None = None
    zone: str | None = None
    synthetic: bool | None = None
    exclude: tuple[str, ...] = ()

    def where(self) -> tuple[str, list[Any]]:
        q, args = "ts>=? AND ts<?", [sort_key(self.since), sort_key(self.until)]
        for column, value in (("event_type", self.event_type), ("node_id", self.node), ("sensor_id", self.sensor),
                              ("zone", self.zone)):
            if value is not None:
                q += f" AND {column}=?"
                args.append(value)
        for hidden in self.exclude:
            q += " AND substr(event_type, 1, ?)!=?"
            args += [len(hidden), hidden]
        return q + _only(self.synthetic), args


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
    q, args = sel.where()
    n, newest = c.db.execute(f"SELECT COUNT(*), MAX(rowid) FROM events WHERE {q} AND rowid>?",
                             (*args, above)).fetchone()
    return n, newest if n else max(above, 0)


def _read(c: CoreService, sel: Selection, at: Position, limit: int, newest_first: bool) -> list[tuple]:
    q, args = sel.where()
    q += " AND rowid>? AND rowid<=?"
    args += [at.low, at.high]
    if at.ts is not None:
        q += f" AND (ts, rowid) {'<' if newest_first else '>'} (?, ?)"
        args += [at.ts, at.row]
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


def batches(c: CoreService, sel: Selection, size: int = BATCH) -> Iterator[list[dict[str, Any]]]:
    """All matching events stored when this starts, oldest first, never more than `size` of them in memory."""
    at = Position(high=_arrivals(c, sel, -1)[1])
    while True:
        rows = _read(c, sel, at, size, False)
        if rows:
            at = at._replace(ts=rows[-1][0], row=rows[-1][1])
            yield [json.loads(body) for _, _, body in rows]
        if len(rows) < size:
            return


def choices(c: CoreService, sel: Selection) -> dict[str, list]:
    """What a range holds to filter by: event types with their counts, zones, nodes and sensors. Only from events the
    selection may see: a sensor that sent nothing but excluded types is not named, and nothing excluded is counted."""
    q, args = sel.where()
    rows = c.db.execute(f"SELECT event_type, node_id, sensor_id, zone, COUNT(*) FROM events WHERE {q} "
                        "GROUP BY event_type, node_id, sensor_id, zone", args).fetchall()
    types: dict[str, int] = {}
    for kind, _, _, _, n in rows:
        types[kind] = types.get(kind, 0) + n
    return {"types": [{"name": k, "count": n} for k, n in sorted(types.items())],
            "zones": sorted({r[3] for r in rows if r[3]}), "nodes": sorted({r[1] for r in rows}),
            "sensors": sorted({r[2] for r in rows})}
