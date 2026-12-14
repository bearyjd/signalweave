"""Pure functions over event dicts (as returned by CoreService.events)."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone, tzinfo
from statistics import median
from typing import Any, Iterable

from signalweave_events import parse_ts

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


def incomplete_days(events: Iterable[Ev], tz: tzinfo = timezone.utc, *, now: datetime | None = None,
                    sensor_suffix: str = "-cam", max_gap: timedelta = timedelta(minutes=30)) -> set[str]:
    """Days whose counts cannot be trusted: a camera reported failure, its heartbeats stopped for
    longer than `max_gap`, or the day is not over."""
    out: set[str] = set()

    def mark(a: datetime, b: datetime) -> None:
        first, last = a.astimezone(tz).date(), b.astimezone(tz).date()
        out.update((first + timedelta(i)).isoformat() for i in range((last - first).days + 1))

    now = now or datetime.now(timezone.utc)
    down: dict[tuple, datetime] = {}
    seen: dict[tuple, datetime] = {}
    beats: set[tuple] = set()
    for e in sorted(events, key=lambda e: parse_ts(e["timestamp"])):
        if e["event_type"] != "sensor.health" or not e["sensor_id"].endswith(sensor_suffix):
            continue
        sid = (e.get("node_id"), e["sensor_id"])
        t, state = parse_ts(e["timestamp"]), e["metadata"]["state"]
        if sid in beats and t - seen[sid] > max_gap:
            mark(seen[sid], t)
        seen[sid] = t
        if state == "ok":
            beats.add(sid)
        if state in ("ok", "recovered"):
            if sid in down:
                mark(down.pop(sid), t)
        else:
            down.setdefault(sid, t)
            mark(t, t)
    for start in down.values():  # still failing
        mark(start, now)
    for sid in beats:  # went quiet and has not come back
        if now - seen[sid] > max_gap:
            mark(seen[sid], now)
    mark(now, now)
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
    seen: dict[str, list[bool]] = defaultdict(list)
    for e in events:
        if e["event_type"] == "weather.observation" and e["metadata"].get("raining") is not None:
            seen[local_time(e, tz).date().isoformat()].append(e["metadata"]["raining"])
    return weather_effect_by_day(daily, {day: (len(obs), sum(obs)) for day, obs in seen.items()},
                                 skip=skip, wet_share=wet_share, min_days=min_days)


def weather_effect_by_day(daily: dict[str, int], rain: dict[str, tuple[int, int]], *,
                          skip: set[str] | None = None, wet_share: float = 0.25, min_days: int = 3) -> dict:
    """`weather_effect` from per-day totals: {local day: (observations, of which raining)}."""
    groups: dict[str, list[int]] = {"wet": [], "dry": []}
    for day, n in daily.items():
        if day not in (skip or set()) and (obs := rain.get(day)):
            groups["wet" if obs[1] / obs[0] >= wet_share else "dry"].append(n)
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
