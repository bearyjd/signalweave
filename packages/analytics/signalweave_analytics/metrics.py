"""Pure functions over event dicts (as returned by CoreService.events)."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone, tzinfo
from statistics import median
from typing import Any, Iterable

from signalweave_events import parse_ts

from .spans import Spans, local_hour_span

Ev = dict[str, Any]


def local_time(e: Ev, tz: tzinfo = timezone.utc) -> datetime:
    return parse_ts(e["timestamp"]).astimezone(tz)


def arrivals_by_day(events: Iterable[Ev], tz: tzinfo = timezone.utc, event_type: str = "vision.vehicle.entered",
                    first: date | None = None, last: date | None = None) -> dict[str, int]:
    """Counts per local day from `first` to `last` (default: the days of the events given). Days with no arrivals are
    0, not absent; whether a 0 means "quiet" or "nobody was watching" is not known here (see `spans.left_out`)."""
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
    if first is None or last is None:
        if not days:
            return {}
        first, last = first or min(days), last or max(days)
    return {(d := (first + timedelta(i)).isoformat()): c[d] for i in range((last - first).days + 1)}


def first_entries(events: Iterable[Ev], tz: tzinfo = timezone.utc, event_type: str = "vision.vehicle.entered",
                  per_day: bool = False) -> list[datetime]:
    """The local time of the first entry of each visit (node and track), or with `per_day` of the first on each local
    day, as `arrivals_by_day` counts: a move to another zone is no further visit."""
    first: dict[tuple, datetime] = {}
    for e in events:
        if e["event_type"] == event_type:
            t = local_time(e, tz)
            visit = (e.get("node_id"), e["metadata"].get("track_id") or e.get("event_id"), per_day and t.date())
            if visit not in first or t.timestamp() < first[visit].timestamp():
                first[visit] = t
    return list(first.values())


def dwell_durations(events: Iterable[Ev]) -> list[float]:
    """Seconds from the first entry to the last exit of each visit (node and track), whatever zones it crossed.
    A visit is skipped unless each of its entries has an exit (it may still be present, or an event was lost) and
    none of its exits is older than its first entry (it began before these events)."""
    visits: dict[tuple, tuple[list[datetime], list[datetime]]] = {}
    for e in events:
        tid = e["metadata"].get("track_id")
        if tid and e["event_type"] in ("vision.vehicle.entered", "vision.vehicle.exited"):
            sides = visits.setdefault((e.get("node_id"), tid), ([], []))
            sides[e["event_type"] == "vision.vehicle.exited"].append(parse_ts(e["timestamp"]))
    return [(max(out) - min(into)).total_seconds() for into, out in visits.values()
            if into and len(into) == len(out) and min(out) >= min(into)]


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
    """7x24 grid, row 0 = Monday, in `tz`. A visit counts once a day, in the hour of its first entry, so that the
    cells add up to the arrivals by day."""
    grid = [[0] * 24 for _ in range(7)]
    for t in first_entries(events, tz, event_type, per_day=True):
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


def week_of(day: date) -> str:
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


def weekly(daily: dict[str, int], again: dict[str, int] | None = None) -> dict[str, int]:
    """ISO-week totals of a daily series. `again`: what the days of a week count more than once (see
    `counted_again`)."""
    out: dict[str, int] = {}
    for day, n in daily.items():
        key = week_of(date.fromisoformat(day))
        out[key] = out.get(key, 0) + n
    return {key: n - (again or {}).get(key, 0) for key, n in out.items()}


def counted_again(events: Iterable[Ev], daily: dict[str, int], tz: tzinfo = timezone.utc,
                  event_type: str = "vision.vehicle.entered") -> dict[str, int]:
    """By ISO week: how much more the days of `daily` (`arrivals_by_day`) add up to than there were visits, because a
    visit is counted on each day on which it was seen."""
    seen: set[tuple] = set()
    for e in events:
        if e["event_type"] == event_type and (day := local_time(e, tz).date()).isoformat() in daily:
            seen.add((e.get("node_id"), e["metadata"].get("track_id") or e.get("event_id"), day))
    days = Counter((node, track, week_of(day)) for node, track, day in seen)
    out: Counter[str] = Counter()
    for (_, _, week), n in days.items():
        out[week] += n - 1
    return dict(out)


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
    """`weather_effect` from per-day totals: {local day: (observations, of which raining)}. `days_left_out`: the days of
    `daily` that were not compared, because they are in `skip` or have no observation."""
    groups: dict[str, list[int]] = {"wet": [], "dry": []}
    strata = wet_days(rain, wet_share)
    for day, n in daily.items():
        if day not in (skip or set()) and day in strata:
            groups["wet" if strata[day] else "dry"].append(n)
    out = {k: {"days": len(v), "median": median(v) if v else None} for k, v in groups.items()}
    out["enough_data"] = all(len(v) >= min_days for v in groups.values())
    out["days_compared"] = sum(map(len, groups.values()))
    out["days_left_out"] = len(daily) - out["days_compared"]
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


KINDS = ("vehicle", "person", "animal", "package")


def visits_by_day(events: Iterable[Ev], tz: tzinfo = timezone.utc,
                  again: Counter[tuple[str, str | None, str]] | None = None) -> Counter[tuple[str, str | None, str]]:
    """Visits by (local day, zone, kind), counted as in `arrivals_by_day` and `zone_counts`; the zone None is the whole
    site. A visit through two zones counts once in each and once for the site, so the zones do not add up to it.
    `events` can be a year of them, read one after the other: in order of time, but for those of about a day.
    `again` gets, by (ISO week, zone, kind), how much more the days of the week add up to than there were visits."""
    seen: dict[date, set[tuple]] = {}
    of_week: dict[str, set[tuple]] = {}
    c: Counter[tuple[str, str | None, str]] = Counter()
    for e in events:
        kind, _, what = e["event_type"].removeprefix("vision.").partition(".")
        if kind not in KINDS or what != "entered" and e["event_type"] != "vision.person.detected":
            continue
        on = local_time(e, tz).date()
        week = week_of(on)
        if on not in seen:
            seen = {day: keys for day, keys in seen.items() if day >= on - timedelta(3)} | {on: set()}
        if week not in of_week:
            near = week_of(on - timedelta(7)), week_of(on + timedelta(7))
            of_week = {w: keys for w, keys in of_week.items() if w in near} | {week: set()}
        day = on.isoformat()
        visit = e.get("node_id"), e["metadata"].get("track_id") or e.get("event_id")
        for zone in {None, e.get("zone") or None}:
            if (key := (*visit, zone, kind)) not in seen[on]:
                seen[on].add(key)
                c[day, zone, kind] += 1
                if key not in of_week[week]:
                    of_week[week].add(key)
                elif again is not None:
                    again[week, zone, kind] += 1
    return c


CROSSERS = ("person", "vehicle", "animal")


def crossing_of(event_type: str) -> tuple[str, str] | None:
    """(what, "in" or "out") of a passage at a line (ADR-0038); None for any other type."""
    family, _, rest = event_type.partition(".")
    kind, _, way = rest.partition(".crossed_")
    return (kind, way) if family == "vision" and kind in CROSSERS and way in ("in", "out") else None


def crossings_by_day(events: Iterable[Ev], tz: tzinfo = timezone.utc) -> Counter[tuple[str, str, str, str]]:
    """Passages by (local day, line, kind, "in" or "out"). Each one counts: nothing tells that two were of the same
    visit. In minus out is not the number inside, because every passage that was missed stays in that sum."""
    c: Counter[tuple[str, str, str, str]] = Counter()
    for e in events:
        if e.get("zone") and (what := crossing_of(e["event_type"])):
            c[local_time(e, tz).date().isoformat(), e["zone"], *what] += 1
    return c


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
                          outages: Spans | None = None, incidents: Spans | None = None) -> dict[str, Any]:
    """Usual arrivals in each hour of the week: the median over past local days with that weekday, in 7x24 grids
    (row 0 = Monday). Days with no arrivals count as 0 once they lie inside the covered range; `skip` days
    (outages, today) are left out, as in detect_anomalies. With `strata` ({day: wet}) there are also grids for
    wet and dry days. `span` is the first and last local day covered (default: the days of the events given;
    pass the keys of `arrivals_by_day` to avoid reading every heartbeat's time).
    A cell with fewer than `min_days` days behind it is None, never a guess.
    Daylight saving: when a local hour happens twice (fall back) only its first pass is counted, so the cell holds one
    hour of arrivals, not two; when an hour does not exist (spring forward) that day is left out of that cell's median
    instead of counting as a quiet 0.
    With `outages` (see spans.py) an hour that was not watched throughout is left out of that cell's median on
    that day only; the other hours of the day still count. `cell_days` says how many days are behind each cell and
    `outage_hours` how many were left out for that reason, so a page can say a cell is still learning or incomplete.
    Only pass authorized incident spans to a private review. Nonempty spans add an incident_hours grid.
    An hour lost to both an outage and an incident is counted only as an outage."""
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
    has_incidents = incidents is not None and bool(incidents.spans)
    if not seen:
        blank = {k: [[0] * 24 for _ in range(7)] for k in groups}
        if has_incidents:
            out["incident_hours"] = blank
        return {**out, **{k: [[None] * 24 for _ in range(7)] for k in groups}, "days": {k: [0] * 7 for k in groups},
                "cell_days": blank, "outage_hours": blank}
    first, last = min(seen), max(seen)
    all_days = [(first + timedelta(i)).isoformat() for i in range((last - first).days + 1)]
    gaps = _missing_hours(first, last, tz)
    lost: dict[str, set[int]] = {}
    excluded: dict[str, set[int]] = {}
    if has_incidents or (outages is not None and outages.spans):
        for d in all_days:
            for h in range(24):
                hour_span = local_hour_span(date.fromisoformat(d), h, tz)
                if hour_span is None or h in gaps.get(d, ()):
                    continue
                if outages is not None and outages.hits(*hour_span):
                    lost.setdefault(d, set()).add(h)
                elif incidents is None or not incidents.hits(*hour_span):
                    continue
                excluded.setdefault(d, set()).add(h)
    for name, keep in groups.items():
        by_weekday: list[list[str]] = [[] for _ in range(7)]
        for d in all_days:
            if d not in skip and keep(d):
                by_weekday[date.fromisoformat(d).weekday()].append(d)
        cells = [[_cell(per, days, h, gaps, min_days, excluded) for h in range(24)] for days in by_weekday]
        out[name] = [[v for v, _ in row] for row in cells]
        out.setdefault("cell_days", {})[name] = [[n for _, n in row] for row in cells]
        out.setdefault("outage_hours", {})[name] = [
            [sum(h in lost.get(d, ()) and h not in gaps.get(d, ()) for d in days) for h in range(24)]
            for days in by_weekday]
        if has_incidents:
            out.setdefault("incident_hours", {})[name] = [
                [sum(h in excluded.get(d, ()) and h not in lost.get(d, ()) for d in days) for h in range(24)]
                for days in by_weekday]
        out.setdefault("days", {})[name] = [len(days) for days in by_weekday]
    return out
