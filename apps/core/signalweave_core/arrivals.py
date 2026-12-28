"""The arrivals of a period, day by day, with what was watched of it (ADR-0029). The summary, the digest, the learning
progress and the drift check, on the dashboard and for Home Assistant, all begin here, so that they leave out the same
days. `totals` counts the same way for the reports."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, tzinfo
from typing import Any, NamedTuple

from signalweave_analytics import arrivals_by_day, local_midnight, visits_by_day
from signalweave_analytics.metrics import CROSSERS, KINDS, crossing_of, crossings_by_day, week_of
from signalweave_analytics.spans import GAP, Spans, Times, day_periods, hours_of_week, over, reasons_in
from signalweave_events import format_ts, parse_ts

from . import storagewatch
from .coverage import COUNTED, Coverage, Scope, coverage
from .service import CoreService, Places


@dataclass
class Arrivals:
    scope: Scope
    coverage: Coverage
    events: list[dict[str, Any]]  # what the cameras saw, oldest first, as far back as all of it is still stored
    daily: dict[str, int]  # every local day from the first camera or event up to today
    skip: set[str]  # the days that must not be learned from or judged, with today
    spans: Spans  # the time that was not watched, or of which that is not known
    today: str
    crossings: list[dict[str, Any]]  # at the lines of the cameras (ADR-0038): in none of the above


def arrivals(core: CoreService, since: datetime, now: datetime, tz: tzinfo, synthetic: bool | None,
             viewer_zones: tuple[tuple[str, str, str], ...] | None = None, hours: tzinfo | None = None) -> Arrivals:
    """`hours`: as in `Scope`."""
    with core.snapshot():
        scope = Scope(COUNTED, synthetic=synthetic, viewer_zones=viewer_zones, hours=hours)
        cov = coverage(core, since, now, now, scope)
        # some of the older events are gone: what is left is no count
        since = cov.counted_from
        events = core.events(prefix="vision.", since=format_ts(since), synthetic=synthetic, zones=viewer_zones)
        crossings = [e for e in events if crossing_of(e["event_type"])]
        events = [e for e in events if not crossing_of(e["event_type"])] if crossings else events
    began = [max(since, stretches[0].start) for stretches in cov.sensors.values()]
    began += [parse_ts(e["timestamp"]) for e in events[:1]]
    today = now.astimezone(tz).date()
    daily = arrivals_by_day(events, tz, first=min(began).astimezone(tz).date(), last=today) if began else {}
    skip = cov.left_out(day_periods(daily, tz), days=True) | {today.isoformat()}
    return Arrivals(scope, cov, events, daily, skip, cov.spans(), today.isoformat(), crossings)


WAYS = {f"{column}_{way}": (kind, way) for column, kind in (("people", "person"), ("vehicles", "vehicle"),
                                                            ("animals", "animal")) for way in ("in", "out")}
assert {kind for kind, _ in WAYS.values()} == set(CROSSERS)
PASSAGES = tuple(f"vision.{kind}.crossed_{way}" for kind, way in WAYS.values())


def lines_json(a: Arrivals, tz: tzinfo, core: CoreService | None = None) -> dict[str, dict[str, Any]]:
    """The passages at each line: of the whole period, of today, of each day that had one, and of each week (those of
    `coverage_json`). As in `totals`, a count is None if nothing was counted and nobody is known to have been watching.
    `watched_today` and `watched_by_week`: the coverage of today and of each week; that of the period is with the
    coverage. Like that one they are only there for who is told of the lines. `core`: a day
    of 25 hours can begin before a period of 24 does, and what is missing of it is read there (in its snapshot).
    `gone`: no camera has a line of this name any more. A viewer is never told of such a line."""
    counts, cov = crossings_by_day(a.crossings, tz), a.coverage
    days = sorted({day for day, *_ in counts})
    start = local_midnight(date.fromisoformat(a.today), tz)
    of_today, whole = counts, cov
    if core is not None and start < cov.since:
        scope = a.scope
        whole = coverage(core, start, cov.now, cov.now, scope)
        found = core.events(prefix="vision.", since=format_ts(whole.counted_from), synthetic=scope.synthetic,
                            zones=scope.viewer_zones)
        of_today = crossings_by_day((e for e in found if crossing_of(e["event_type"])), tz)

    def of(line: str, which: Iterable[str], counts: Counter = counts) -> dict[str, int]:
        which = list(which)
        return {column: sum(counts[day, line, *what] for day in which) for column, what in WAYS.items()}
    weeks = _weeks([*a.daily, *days])
    of_weeks = [(key, *_week(monday, tz)) for key, monday in weeks.items()]
    in_week = {key: [day for day in days if week_of(date.fromisoformat(day)) == key] for key in weeks}
    out = {}
    named = {line for c in (counts, of_today) for _, line, *_ in c}
    for line in sorted({*cov.lines_to_list, *whole.lines_to_list, *named}):
        seen = {**over(cov.of_line(line), [("all", cov.since, cov.until)]),
                **over(whole.of_line(line), [("today", start, cov.until)])}
        weekly_seen = over(cov.of_line(line), of_weeks)

        def known(n: dict[str, int], times: Times) -> dict[str, int | None]:
            return {column: v if v or times.seconds()["some_s"] else None for column, v in n.items()}
        out[line] = {"total": known(of(line, days), seen["all"]),
                     "today": known(of(line, [a.today], of_today), seen["today"]),
                     "by_day": {day: n for day in days if any((n := of(line, [day])).values())},
                     "by_week": {w: known(of(line, in_week[w]), weekly_seen[w]) for w in weeks},
                     **({"gone": True} if cov.lines is not None and line not in cov.lines_now else {}),
                     **({} if cov.lines is None else {
                         "watched_today": {"state": seen["today"].state, **seen["today"].seconds()},
                         "watched_by_week": {w: {"state": weekly_seen[w].state, **weekly_seen[w].seconds()}
                                             for w in weeks}})}
    return out


def _weeks(days: Iterable[str]) -> dict[str, date]:
    """The ISO weeks of these days, each with its Monday, oldest first."""
    mondays = sorted({date.fromisoformat(day) - timedelta(days=date.fromisoformat(day).weekday()) for day in days})
    return {week_of(monday): monday for monday in mondays}


def coverage_json(a: Arrivals, tz: tzinfo) -> dict[str, Any]:
    """The coverage of the period, and the same by the keys of the counts: days, weeks, zones, hours of the week."""
    cov = a.coverage

    def say(times: Times) -> dict[str, Any]:
        return {"state": times.state, **times.seconds()}

    def by(periods: list[tuple[str, datetime, datetime]]) -> dict[str, Any]:
        times = cov.over(periods)
        return {key: {**say(times[key]), "over": end <= cov.now} for key, _, end in periods}

    days = day_periods(a.daily, tz)
    weeks = _weeks(a.daily)
    return {
        **cov.as_json(), "days": by(days),
        "weeks": by([(key, *_week(monday, tz)) for key, monday in weeks.items()]),
        "zones": None if cov.zones is None else {
            zone: say(over(site, [(zone, cov.since, cov.until)])[zone]) for zone, site in cov.zones.items()},
        **({"lines": {line: say(over(site, [(line, cov.since, cov.until)])[line]) for line, site in cov.lines.items()}}
           if cov.lines else {}),
        "hour_of_week": [[{k: v for k, v in cell.seconds().items() if k in ("watched_s", "length_s")} for cell in row]
                         for row in hours_of_week(cov.site, tz)]}


def known_only(seen: Arrivals, tz: tzinfo, figures: dict[str, Any], coverage: dict[str, Any]) -> dict[str, Any]:
    """The same figures of a summary, with None for each 0 of which it is not known that it is one: nobody is known to
    have been watching then, or something that belongs to it cannot be shown. `coverage`: `coverage_json` of it."""
    def told(count: Any, some: Any) -> Any:
        return count if count or some else None

    def by(counts: dict[str, int], times: dict[str, Any]) -> dict[str, int | None]:
        return {key: told(n, times.get(key, {}).get("some_s")) for key, n in counts.items()}
    days, weeks, some = coverage["days"], coverage["weeks"], coverage["some_s"]
    site = seen.coverage.site
    return {
        **figures,
        **{name: by(figures[name], times) for name, times in (
            ("arrivals_by_day", days), ("departures_by_day", days),
            ("arrivals_by_week", weeks), ("departures_by_week", weeks))},
        "heatmap": [[told(n, times.some) for n, times in zip(*rows, strict=True)]
                    for rows in zip(figures["heatmap"], hours_of_week(seen.coverage.site, tz), strict=True)],
        "occupancy": {hour: told(n, some) for hour, n in figures["occupancy"].items()},
        "busiest_hours": [(hour, told(n, some)) for hour, n in figures["busiest_hours"]],
        "anomalies": [{**a, "value": told(a["value"], days.get(a["day"], {}).get("some_s"))}
                      for a in figures["anomalies"]],
        "visits": told(figures["visits"], some),
        # who is there is about now, whatever was watched before
        "vehicles_present": told(figures["vehicles_present"], bool(site) and site[-1].some)}


def _week(monday: date, tz: tzinfo) -> tuple[datetime, datetime]:
    first, last = day_periods([monday.isoformat(), (monday + timedelta(days=6)).isoformat()], tz)
    return first[1], last[2]


# -- reports ----------------------------------------------------------------------------------------------
DAY = timedelta(days=1)
COUNTS = {"vehicles": "vehicle", "people": "person", "animals": "animal", "packages": "package"}


class Period(NamedTuple):
    name: str  # as the summary names its days and weeks
    start: datetime
    end: datetime
    days: tuple[date, ...]


def periods(since: date, until: date, by: str, now: datetime, tz: tzinfo) -> list[Period]:
    """The local days from `since` up to `until`, which is not among them, or (`by` "week") every ISO week they touch,
    always whole. Those that have not begun are left out."""
    out: list[Period] = []
    first = since - since.weekday() * DAY if by == "week" else since
    while first < until:
        days = tuple(first + n * DAY for n in range(7 if by == "week" else 1))
        start, end = _week(first, tz) if by == "week" else day_periods([first.isoformat()], tz)[0][1:]
        if start >= now:
            break
        out.append(Period(week_of(first) if by == "week" else first.isoformat(), start, end, days))
        first = days[-1] + DAY
    return out


VISITS = (*(f"vision.{kind}.entered" for kind in KINDS), "vision.person.detected")


def _in_parts(core: CoreService, since: datetime, until: datetime, synthetic: bool, viewer_zones,
              kinds: tuple[str, ...] = VISITS) -> Iterator[dict]:
    """What the cameras saw, a day at a time: a year of it need not fit into memory."""
    while since < until:
        end = min(since + DAY, until)
        for kind in kinds:
            yield from core.events(kind, since=format_ts(since), until=format_ts(end), synthetic=synthetic,
                                   zones=viewer_zones)
        since = end


def totals(core: CoreService, asked: list[Period], now: datetime, tz: tzinfo, synthetic: bool,
           viewer_zones: tuple[tuple[str, str, str], ...] | None = None,
           hours: tzinfo | None = None) -> list[dict[str, Any]]:
    """The visits in each period, one row for the site and one for each zone, with what was watched of it. A count that
    is not known is None: nothing was counted, and nobody is known to have been watching. Any other is what was counted,
    so in a period that was only partly watched the real number may be higher. After them a row for each line (`area`
    "line", ADR-0038), with the passages under `WAYS` and no visits: only these rows have those keys. For an account
    that is limited to `Places` the row "site" is the total of those."""
    if not asked:
        return []
    with core.snapshot():
        # from the first instant of the first date to the last of the last one, also where midnight comes twice
        since = local_midnight(asked[0].days[0], tz, until=True)
        # but nothing of tomorrow, which a clock that is fast may name, as on the dashboard
        until = local_midnight(min(asked[-1].days[-1], now.astimezone(tz).date()) + DAY, tz)
        scope = Scope(COUNTED, synthetic=synthetic, viewer_zones=viewer_zones, any_kind=True, hours=hours)
        cov = coverage(core, since, until, now, scope)
        # a 0 is one for vehicles only while a camera that can tell them watched
        cars = coverage(core, since, until, now, replace(scope, any_kind=False)) if cov.no_vehicles else cov
        again: Counter[tuple[str, str | None, str]] = Counter()
        visits = visits_by_day(_in_parts(core, cov.counted_from, until, synthetic, viewer_zones), tz, again)
        crossed = tuple(kind for kind in PASSAGES if core.events(
            kind, since=format_ts(cov.counted_from), until=format_ts(until), limit=1, synthetic=synthetic,
            zones=viewer_zones))
        passages = crossings_by_day(_in_parts(core, cov.counted_from, until, synthetic, viewer_zones, crossed), tz)
        # none for a viewer: their coverage names no loss
        nodes = {x["node_id"] for x in cov.losses}
        losses = [x for x in storagewatch.recent_losses(core, now) if x["node"] in nodes] if nodes else []
    spans = [(p.name, p.start, p.end) for p in asked]
    areas = []
    for zone in (None, *sorted({*cov.to_list, *(zone for _, zone, _ in visits if zone)})):
        site = cov.site if zone is None else cov.of_zone(zone)
        areas.append((zone, over(site, spans), reasons_in(site, spans), cov.pending_in(zone),
                      over(cars.site if zone is None else cars.of_zone(zone), spans), cov.notes_in(zone)))
    lines = []
    for line in sorted({*cov.lines_to_list, *(line for _, line, *_ in passages)}):
        site, pending, notes = cov.about_line(line)
        lines.append((line, over(site, spans), reasons_in(site, spans), pending, notes))
    out = []

    def row(p: Period, area: str, name: str | None, counts: dict[str, int | None], times: Times, why: Iterable[str],
            changed: set[str], pending: Spans, notes: list) -> dict[str, Any]:
        return {
            "period": p.name, "starts": p.start.astimezone(tz).isoformat(" ", "seconds"),
            "ends": p.end.astimezone(tz).isoformat(" ", "seconds"), "timezone": str(tz), "ended": p.end <= now,
            "area": area, "zone": name, "data": "simulated" if synthetic else "real", **counts,
            "state": times.state, **times.seconds(), "reasons": sorted(why), "setup_changes": sorted(changed),
            # what a node saw in the last minutes, or while it was not heard, may still come
            # (`pending`: also where another reason stands before "not_heard", such as a fault or a deletion)
            "may_change": now - p.end < GAP or "not_heard" in why or pending.hits(p.start, p.end),
            "figures": "all" if viewer_zones is None else "places" if isinstance(viewer_zones, Places) else "limited",
            "view_notes": sorted({n.what for n in notes if n.start < p.end and n.end > p.start}),
            # Lost events have no time of their own. Only of a period that began before core was told of them can
            # it be that they are missing from it.
            "node_losses": [f"{x['node']} {what}" for x in losses for what, at in (
                (f"lost {x['lost']}", x["lost_at"]), ("store damaged", x["damaged_at"])) if at and p.start < at]}

    for p in asked:
        changes = [c for c in cov.changes if p.start <= parse_ts(c["at"]) < p.end]
        for zone, times, reasons, pending, of_cars, notes in areas:
            # a visit is one of each day on which it was seen, but one of the week
            counts = {column: sum(visits[day.isoformat(), zone, kind] for day in p.days)
                      - (again[p.name, zone, kind] if len(p.days) > 1 else 0)
                      for column, kind in COUNTS.items()}
            out.append(row(
                p, "site" if zone is None else "zone", zone,
                {column: n if n or (of_cars if column == "vehicles" else times)[p.name].seconds()["some_s"] else None
                 for column, n in counts.items()}, times[p.name], reasons[p.name],
                {c["what"] for c in changes if zone is None or (
                    c["zone"] == zone and not c["what"].startswith("line_"))}, pending, notes))
        for line, times, reasons, pending, notes in lines:
            some = times[p.name].seconds()["some_s"]
            ways = {column: sum(passages[day.isoformat(), line, *what] for day in p.days)
                    for column, what in WAYS.items()}
            out.append({
                **row(p, "line", line, dict.fromkeys(COUNTS), times[p.name], reasons[p.name],
                      {c["what"] for c in changes if c["zone"] == line and c["what"].startswith("line_")},
                      pending, notes),
                **{column: n if n or some else None for column, n in ways.items()}})
    return out
