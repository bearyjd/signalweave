"""The arrivals of a period, day by day, with what was watched of it (ADR-0029). The summary, the digest, the learning
progress and the drift check, on the dashboard and for Home Assistant, all begin here, so that they leave out the same
days."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

from signalweave_analytics import arrivals_by_day
from signalweave_analytics.spans import Spans, Times, day_periods, hours_of_week, over
from signalweave_events import format_ts, parse_ts

from .coverage import Coverage, Scope, coverage
from .service import CoreService

# what the figures count: vehicles, and the visits to each zone
COUNTED = ("vision.vehicle.", "vision.person.", "vision.animal.", "vision.package.")


@dataclass
class Arrivals:
    scope: Scope
    coverage: Coverage
    events: list[dict[str, Any]]  # what the cameras saw, oldest first, as far back as all of it is still stored
    daily: dict[str, int]  # every local day from the first camera or event up to today
    skip: set[str]  # the days that must not be learned from or judged, with today
    spans: Spans  # the time that was not watched, or of which that is not known
    today: str


def arrivals(core: CoreService, since: datetime, now: datetime, tz: tzinfo, synthetic: bool | None,
             viewer_zones: tuple[tuple[str, str, str], ...] | None = None) -> Arrivals:
    with core.snapshot():
        scope = Scope(COUNTED, synthetic=synthetic, viewer_zones=viewer_zones)
        cov = coverage(core, since, now, now, scope)
        # some of the older events are gone: what is left is no count
        since = max(since, cov.known_from or since)
        events = core.events(prefix="vision.", since=format_ts(since), synthetic=synthetic, zones=viewer_zones)
    began = [max(since, stretches[0].start) for stretches in cov.sensors.values()]
    began += [parse_ts(e["timestamp"]) for e in events[:1]]
    today = now.astimezone(tz).date()
    daily = arrivals_by_day(events, tz, first=min(began).astimezone(tz).date(), last=today) if began else {}
    skip = cov.left_out(day_periods(daily, tz), days=True) | {today.isoformat()}
    return Arrivals(scope, cov, events, daily, skip, cov.spans(), today.isoformat())


def coverage_json(a: Arrivals, tz: tzinfo) -> dict[str, Any]:
    """The coverage of the period, and the same by the keys of the counts: days, weeks, zones, hours of the week."""
    cov = a.coverage

    def say(times: Times) -> dict[str, Any]:
        return {"state": times.state, **times.seconds()}

    def by(periods: list[tuple[str, datetime, datetime]]) -> dict[str, Any]:
        times = cov.over(periods)
        return {key: {**say(times[key]), "over": end <= cov.now} for key, _, end in periods}

    days = day_periods(a.daily, tz)
    weeks: dict[str, date] = {}
    for day in a.daily:
        monday = date.fromisoformat(day) - timedelta(days=date.fromisoformat(day).weekday())
        year, week, _ = monday.isocalendar()
        weeks.setdefault(f"{year}-W{week:02d}", monday)
    return {
        **cov.as_json(), "days": by(days),
        "weeks": by([(key, *_week(monday, tz)) for key, monday in weeks.items()]),
        "zones": None if cov.zones is None else {
            zone: say(over(site, [(zone, cov.since, cov.until)])[zone]) for zone, site in cov.zones.items()},
        "hour_of_week": [[{k: v for k, v in cell.seconds().items() if k in ("watched_s", "length_s")} for cell in row]
                         for row in hours_of_week(cov.site, tz)]}


def _week(monday: date, tz: tzinfo) -> tuple[datetime, datetime]:
    first, last = day_periods([monday.isoformat(), (monday + timedelta(days=6)).isoformat()], tz)
    return first[1], last[2]
