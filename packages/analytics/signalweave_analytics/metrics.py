"""Pure functions over event dicts (as returned by CoreService.events)."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone, tzinfo
from statistics import median
from typing import Any, Iterable

from signalweave_events import parse_ts

from .spans import Spans, local_hour_span

Ev = dict[str, Any]


def local_time(e: Ev, tz: tzinfo = timezone.utc) -> datetime:
    return parse_ts(e["timestamp"]).astimezone(tz)


def arrivals_by_day(events: Iterable[Ev], tz: tzinfo = timezone.utc,
                    event_type: str = "vision.vehicle.entered") -> dict[str, int]:
    """Counts per local day. Days inside the covered range with no arrivals are 0, not absent;
    whether a 0 means "quiet" or "sensor down" is decided by incomplete_days()."""
    c: Counter[str] = Counter()
    days: set[date] = set()
    counted: set[tuple] = set()
    for e in events:
        t = local_time(e, tz)
        days.add(t.date())
        if e["event_type"] == event_type:
            # one visit moving between zones is one arrival
            visit = (e.get("node_id"), e["metadata"].get("track_id") or e.get("event_id"), t.date())
            if visit not in counted:
                counted.add(visit)
                c[t.date().isoformat()] += 1
    if not days:
        return {}
    first, last = min(days), max(days)
    return {(d := (first + timedelta(i)).isoformat()): c[d] for i in range((last - first).days + 1)}


def outages(events: Iterable[Ev], *, now: datetime, sensor_suffix: str = "-cam",
            max_gap: timedelta = timedelta(minutes=30),
            retired: Mapping[str, datetime] | None = None) -> list[tuple[str | None, str, datetime, datetime]]:
    """Where a camera could not be counting: (node, sensor, start, end) for each stretch in which it reported
    failure, or its heartbeats stopped for longer than `max_gap` (the end is the next report, or `now` if there
    is none). A failure report alone is a stretch of zero length. Times are the events' own, never the local clock
    of this machine except `now`; a report that goes back in time (a clock step) is ordered by its time, so it
    cannot make a negative stretch. `retired`: node -> when an admin forgot it; a stretch still open then ends there
    (or at `now`, if sooner), because nothing is missing after a node was taken away, but its dead days before are."""
    retired = retired or {}

    def end(node: str | None, start: datetime) -> datetime:
        return max(start, min(retired[node], now)) if node in retired else now

    out: list[tuple[str | None, str, datetime, datetime]] = []
    down: dict[tuple, datetime] = {}
    seen: dict[tuple, datetime] = {}
    beats: set[tuple] = set()
    for e in sorted(events, key=lambda e: parse_ts(e["timestamp"])):
        if e["event_type"] != "sensor.health" or not e["sensor_id"].endswith(sensor_suffix):
            continue
        sid = (e.get("node_id"), e["sensor_id"])
        t, state = parse_ts(e["timestamp"]), e["metadata"]["state"]
        if sid in beats and t - seen[sid] > max_gap:
            out.append((*sid, seen[sid], t))
        seen[sid] = t
        if state == "ok":
            beats.add(sid)
        if state in ("ok", "recovered"):
            if sid in down:
                out.append((*sid, down.pop(sid), t))
        else:
            down.setdefault(sid, t)
            out.append((*sid, t, t))
    for sid, start in down.items():  # still failing
        out.append((*sid, start, end(sid[0], start)))
    for sid in beats:  # went quiet and has not come back
        if now - seen[sid] > max_gap:
            out.append((*sid, seen[sid], end(sid[0], seen[sid])))
    return out


def incomplete_days(events: Iterable[Ev], tz: tzinfo = timezone.utc, *, now: datetime | None = None,
                    sensor_suffix: str = "-cam", max_gap: timedelta = timedelta(minutes=30),
                    retired: Mapping[str, datetime] | None = None) -> set[str]:
    """Days whose counts cannot be trusted: a camera reported failure, its heartbeats stopped for
    longer than `max_gap`, or the day is not over."""
    now = now or datetime.now(timezone.utc)
    found = outages(events, now=now, sensor_suffix=sensor_suffix, max_gap=max_gap, retired=retired)
    return incomplete_days_from_outages(found, tz, now=now)


def incomplete_days_from_outages(found: Iterable[tuple[str | None, str, datetime, datetime]],
                                 tz: tzinfo, *, now: datetime) -> set[str]:
    """Include both local dates of each gap and the unfinished day."""
    spans = [(a, b) for _, _, a, b in found]
    out: set[str] = set()
    for a, b in spans + [(now, now)]:
        first, last = a.astimezone(tz).date(), b.astimezone(tz).date()
        out.update((first + timedelta(i)).isoformat() for i in range((last - first).days + 1))
    return out


def dwell_durations(events: Iterable[Ev]) -> list[float]:
    """Seconds between entered/exited for the same track_id; unmatched entries are skipped
    (a vehicle may still be present, or an event was lost)."""
    entered: dict[str, datetime] = {}
    out: list[float] = []
    for e in sorted(events, key=lambda e: e["timestamp"]):
        tid = e["metadata"].get("track_id")
        if e["event_type"] == "vision.vehicle.entered":
            entered[tid] = parse_ts(e["timestamp"])
        elif e["event_type"] == "vision.vehicle.exited" and tid in entered:
            out.append((parse_ts(e["timestamp"]) - entered.pop(tid)).total_seconds())
    return out


def occupancy_series(events: Iterable[Ev], bucket_min: int = 60,
                     tz: tzinfo = timezone.utc) -> dict[str, int]:
    """Max concurrent vehicles in each bucket, derived from entered/exited events."""
    deltas = []
    for e in events:
        if e["event_type"] == "vision.vehicle.entered":
            deltas.append((parse_ts(e["timestamp"]), 1))  # order by instant, not local wall time
        elif e["event_type"] == "vision.vehicle.exited":
            deltas.append((parse_ts(e["timestamp"]), -1))
    deltas.sort()
    cur, series = 0, defaultdict(int)
    for instant, d in deltas:
        cur = max(0, cur + d)
        t = instant.astimezone(tz)
        key = t.replace(minute=t.minute // bucket_min * bucket_min if bucket_min < 60 else 0,
                        second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")
        series[key] = max(series[key], cur)
    return dict(sorted(series.items()))


def hour_of_week_heatmap(events: Iterable[Ev], event_type: str = "vision.vehicle.entered",
                         tz: tzinfo = timezone.utc) -> list[list[int]]:
    """7x24 grid, row 0 = Monday, in `tz`."""
    grid = [[0] * 24 for _ in range(7)]
    for e in events:
        if e["event_type"] == event_type:
            t = local_time(e, tz)
            grid[t.weekday()][t.hour] += 1
    return grid


def sensor_health(events: Iterable[Ev], now: datetime, stale_after: timedelta = timedelta(minutes=15)
                  ) -> dict[str, dict[str, Any]]:
    """Last-seen per sensor from any event, plus latest explicit sensor.health state.
    A sensor with no events inside `stale_after` is flagged stale (missing data != zero activity)."""
    last: dict[str, datetime] = {}
    state: dict[str, str] = {}
    for e in sorted(events, key=lambda e: e["timestamp"]):
        sid = e["sensor_id"]
        last[sid] = parse_ts(e["timestamp"])
        if e["event_type"] == "sensor.health":
            state[sid] = e["metadata"]["state"]
    return {sid: {"last_seen": t.isoformat(), "stale": now - t > stale_after,
                  "reported_state": state.get(sid, "ok")} for sid, t in last.items()}


def weekly(daily: dict[str, int]) -> dict[str, int]:
    """ISO-week totals of a daily series."""
    out: dict[str, int] = {}
    for day, n in daily.items():
        year, week, _ = date.fromisoformat(day).isocalendar()
        key = f"{year}-W{week:02d}"
        out[key] = out.get(key, 0) + n
    return out


def weather_effect(daily: dict[str, int], events: Iterable[Ev], tz: tzinfo = timezone.utc, *,
                   skip: set[str] | None = None, wet_share: float = 0.25, min_days: int = 3) -> dict:
    """Median daily arrivals on wet and dry days. An association only: weekdays, seasons and sample
    size are not controlled for. Days with unreliable counts or no observations are left out."""
    return weather_effect_by_day(daily, rain_totals(events, tz), skip=skip, wet_share=wet_share, min_days=min_days)


def rain_totals(events: Iterable[Ev], tz: tzinfo = timezone.utc) -> dict[str, tuple[int, int]]:
    """{local day: (observations, of which raining)} from weather.observation events."""
    seen: dict[str, list[bool]] = defaultdict(list)
    for e in events:
        if e["event_type"] == "weather.observation" and e["metadata"].get("raining") is not None:
            seen[local_time(e, tz).date().isoformat()].append(e["metadata"]["raining"])
    return {day: (len(obs), sum(obs)) for day, obs in seen.items()}


def wet_days(rain: dict[str, tuple[int, int]], wet_share: float = 0.25) -> dict[str, bool]:
    """Rain stratum of each local day with observations: True when at least `wet_share` of them say raining."""
    return {day: obs[1] / obs[0] >= wet_share for day, obs in rain.items() if obs[0]}


def weather_effect_by_day(daily: dict[str, int], rain: dict[str, tuple[int, int]], *,
                          skip: set[str] | None = None, wet_share: float = 0.25, min_days: int = 3) -> dict:
    """`weather_effect` from per-day totals: {local day: (observations, of which raining)}."""
    groups: dict[str, list[int]] = {"wet": [], "dry": []}
    strata = wet_days(rain, wet_share)
    for day, n in daily.items():
        if day not in (skip or set()) and day in strata:
            groups["wet" if strata[day] else "dry"].append(n)
    out = {k: {"days": len(v), "median": median(v) if v else None} for k, v in groups.items()}
    out["enough_data"] = all(len(v) >= min_days for v in groups.values())
    return out


def rain_by_day(buckets: Iterable[tuple[str, int, int]], tz: tzinfo = timezone.utc,
                bucket_min: int = 15) -> dict[str, tuple[int, int]] | None:
    """Local-day totals from UTC buckets of (start, observations, raining).

    None when a bucket cannot be assigned to one local day with certainty (the zone's offset is not a
    multiple of the bucket, or changes inside it); the caller then has to read the observations."""
    days: dict[str, tuple[int, int]] = {}
    width = timedelta(minutes=bucket_min)
    for start, observations, raining in buckets:
        first = parse_ts(start)
        local = first.astimezone(tz)
        offset = local.utcoffset()
        if offset % width or (first + width - timedelta(microseconds=1)).astimezone(tz).utcoffset() != offset:
            return None
        day = local.date().isoformat()
        seen, wet = days.get(day, (0, 0))
        days[day] = seen + observations, wet + raining
    return days


def zone_counts(events: Iterable[Ev]) -> dict[str, int]:
    """Visits per zone: each tracked object counts once in each zone it entered."""
    seen: set[tuple] = set()
    c: Counter[str] = Counter()
    for e in events:
        kind = e["event_type"]
        if e.get("zone") and (kind.endswith(".entered") or kind == "vision.person.detected"):
            key = (e.get("node_id"), e["metadata"].get("track_id") or e.get("event_id"), e["zone"])
            if key not in seen:
                seen.add(key)
                c[e["zone"]] += 1
    return dict(c.most_common())


def _missing_hours(first: date, last: date, tz: tzinfo) -> dict[str, set[int]]:
    """Local hours that do not exist (spring forward), per day; only days whose UTC offset changes are examined."""
    out: dict[str, set[int]] = {}
    day, one = first, timedelta(1)
    while day <= last:
        nxt = day + one
        if (datetime(day.year, day.month, day.day, tzinfo=tz).utcoffset()
                != datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz).utcoffset()):
            for h in range(24):
                naive = datetime(day.year, day.month, day.day, h)
                if naive.replace(tzinfo=tz).astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) != naive:
                    out.setdefault(day.isoformat(), set()).add(h)
        day = nxt
    return out


def _cell(per: Counter, days: list[str], hour: int, gaps: dict[str, set[int]], min_days: int,
          lost: dict[str, set[int]] | None = None) -> tuple[float | None, int]:
    """(typical value or None, days behind it). `lost`: hours left out because data was missing."""
    real = [d for d in days if hour not in gaps.get(d, ()) and hour not in (lost or {}).get(d, ())]
    return (median(per[d, hour] for d in real) if len(real) >= min_days else None), len(real)


def hour_of_week_baseline(events: Iterable[Ev], tz: tzinfo = timezone.utc, *,
                          event_type: str = "vision.vehicle.entered",
                          skip: set[str] | None = None, strata: dict[str, bool] | None = None,
                          min_days: int = 3, span: tuple[str, str] | None = None,
                          outages: Spans | None = None) -> dict[str, Any]:
    """Usual arrivals in each hour of the week: the median over past local days with that weekday, in 7x24 grids
    (row 0 = Monday). Days with no arrivals count as 0 once they lie inside the covered range; `skip` days
    (outages, today) are left out, as in detect_anomalies. With `strata` ({day: wet}) there are also grids for
    wet and dry days. `span` is the first and last local day covered (default: the days of the events given;
    pass the keys of `arrivals_by_day` to avoid reading every heartbeat's time).
    A cell with fewer than `min_days` days behind it is None, never a guess.
    Daylight saving: when a local hour happens twice (fall back) only its first pass is counted, so the cell holds one
    hour of arrivals, not two; when an hour does not exist (spring forward) that day is left out of that cell's median
    instead of counting as a quiet 0.
    With `outages` (see spans.py) an hour in which a camera was down or silent is left out of that cell's median on
    that day only; the other hours of the day still count. `cell_days` says how many days are behind each cell and
    `outage_hours` how many were left out for that reason, so a page can say a cell is still learning or incomplete."""
    skip = skip or set()
    per: Counter[tuple[str, int]] = Counter()
    seen: set[date] = set()
    counted: set[tuple] = set()
    for e in events:
        if span is not None and e["event_type"] != event_type:
            continue
        t = local_time(e, tz)
        seen.add(t.date())
        if e["event_type"] == event_type and not t.fold:  # fold=1: the repeated hour's second pass is not counted
            visit = (e.get("node_id"), e["metadata"].get("track_id") or e.get("event_id"), t.date(), t.hour)
            if visit not in counted:
                counted.add(visit)
                per[t.date().isoformat(), t.hour] += 1
    out: dict[str, Any] = {"min_days": min_days}
    groups = {"all": lambda d: True}
    if strata is not None:
        groups |= {"wet": lambda d: strata.get(d) is True, "dry": lambda d: strata.get(d) is False}
    if span is not None:
        seen = {date.fromisoformat(span[0]), date.fromisoformat(span[1])}
    if not seen:
        blank = {k: [[0] * 24 for _ in range(7)] for k in groups}
        return {**out, **{k: [[None] * 24 for _ in range(7)] for k in groups}, "days": {k: [0] * 7 for k in groups},
                "cell_days": blank, "outage_hours": blank}
    first, last = min(seen), max(seen)
    all_days = [(first + timedelta(i)).isoformat() for i in range((last - first).days + 1)]
    gaps = _missing_hours(first, last, tz)
    lost: dict[str, set[int]] = {}
    if outages is not None and outages.spans:
        for d in all_days:
            for h in range(24):
                hour_span = local_hour_span(date.fromisoformat(d), h, tz)
                if hour_span is not None and outages.hits(*hour_span):
                    lost.setdefault(d, set()).add(h)
    for name, keep in groups.items():
        by_weekday: list[list[str]] = [[] for _ in range(7)]
        for d in all_days:
            if d not in skip and keep(d):
                by_weekday[date.fromisoformat(d).weekday()].append(d)
        cells = [[_cell(per, days, h, gaps, min_days, lost) for h in range(24)] for days in by_weekday]
        out[name] = [[v for v, _ in row] for row in cells]
        out.setdefault("cell_days", {})[name] = [[n for _, n in row] for row in cells]
        out.setdefault("outage_hours", {})[name] = [
            [sum(h in lost.get(d, ()) and h not in gaps.get(d, ()) for d in days) for h in range(24)]
            for days in by_weekday]
        out.setdefault("days", {})[name] = [len(days) for days in by_weekday]
    return out
