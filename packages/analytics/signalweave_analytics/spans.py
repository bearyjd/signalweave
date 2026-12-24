"""Stretches of time, and the test an hour of the day is judged by. One place for the rule, so the baseline, the hourly
check and the digest cannot disagree.

The second half answers "was it watching?" from health reports alone (ADR-0029): `replay` for one sensor, `combine` for
several, `over`, `hours_of_week` and `left_out` for the periods a count is shown by. All instants are UTC."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from itertools import pairwise
from typing import Any, Hashable, Iterable, Iterator, Mapping, NamedTuple, Sequence

HOUR = timedelta(hours=1)
GAP = timedelta(minutes=15)  # silence longer than this is a gap, as in the needs-attention list
LIVE = timedelta(minutes=5)  # a report received this close to its stamp proves the clock (as LIVE in alertrules.py)

RULE = ("Watched means that no gap of over 15 minutes is known between two reports of a camera. It does not say that "
        "the picture was usable. Time in which a camera reported a fault, was switched off, was starting or sent "
        "nothing is not watched. Time of which the records are gone, were refused or have not arrived is not known.")
LEFT_OUT_RULE = ("An hour is never called unusual, and is left out of the typical values, if any part of it was not "
                 "watched or that is not known. A day is left out if that is more than 15 minutes of it.")


class Spans:
    """Closed stretches [start, end] of UTC time, merged where they touch. A stretch of zero length is a moment."""

    def __init__(self, spans: Iterable[tuple[datetime, datetime]] = ()):
        merged: list[list[datetime]] = []
        for a, b in sorted((a, max(a, b)) for a, b in spans):  # a stretch that ends before it starts is a moment
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        self.spans = [(a, b) for a, b in merged]
        self._starts = [a for a, _ in self.spans]

    def hits(self, start: datetime, end: datetime) -> bool:
        """Does any stretch touch the hour [start, end)? A stretch that ends exactly at `start` does not (the
        camera was back at the first instant); a moment inside the hour does."""
        i = bisect_left(self._starts, end)  # stretches starting before the hour ends; ends grow with starts
        if not i:
            return False
        a, b = self.spans[i - 1]
        return b > start or (a == b and a >= start)

    def clipped(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        return [(max(a, start), min(b, end)) for a, b in self.spans if a < end and b > start]


def local_midnight(day: date, tz: tzinfo, *, until: bool = False) -> datetime:
    """The UTC instant a local day starts, so that a day is [local_midnight(day), local_midnight(day + 1, until=True)):
    23 or 25 hours when the clocks change. Where midnight itself is skipped, the day starts at the change.

    The two differ only where the clocks go back over midnight into the day before (St. John's until 2011: from 00:01
    to 23:01). Then the end of one day and the start of the next are mixed, and no single range is exactly either. The
    start is the instant after which no earlier date comes back, and `until` the first instant that is not before the
    day: a range from the one to the other never holds an instant of another date, and leaves out the mixed hour."""
    midnight = datetime(day.year, day.month, day.day, tzinfo=tz)
    low, high = sorted(midnight.replace(fold=fold).astimezone(timezone.utc) for fold in (0, 1))
    if low == high:
        return low
    # midnight comes twice or never: a change of the clocks lies between the two readings of it
    before = low.astimezone(tz).utcoffset()
    change = low + timedelta(seconds=bisect_left(range(int((high - low).total_seconds())), True, key=lambda s: (
        low + timedelta(seconds=s)).astimezone(tz).utcoffset() != before))
    reached = [(at, at.astimezone(tz).date() >= day) for at in (low, change, high)]
    if until:
        return next(at for at, there in reached if there)
    return next(at for i, (at, _) in enumerate(reached) if all(there for _, there in reached[i:]))


def local_hour_span(day: date, hour: int, tz: tzinfo) -> tuple[datetime, datetime] | None:
    """The UTC instants an hour of a local day starts and ends (its first pass if it happens twice), or None if the
    hour does not exist (spring forward)."""
    naive = datetime(day.year, day.month, day.day, hour)
    start = naive.replace(tzinfo=tz).astimezone(timezone.utc)
    if start.astimezone(tz).replace(tzinfo=None) != naive:
        return None
    return start, start + HOUR


WATCHED, NOT_WATCHED, UNKNOWN, PARTLY = "watched", "not_watched", "unknown", "partly"
HEALTHY = ("ok", "recovered")
_ALWAYS, _NEVER = (at.replace(tzinfo=timezone.utc) for at in (datetime.min, datetime.max))


class Report(NamedTuple):
    """One health report: when the node says it made it, and when core received it."""
    stamp: datetime
    state: str
    started: bool
    received: datetime

    @property
    def fault(self) -> bool:
        return self.state not in HEALTHY and self.state != "disabled"


class ViewReport(NamedTuple):
    """What a camera said of its own view (`sensor.view`): how it was at `stamp`, and since when."""
    stamp: datetime
    view: str
    lasted: timedelta = timedelta(0)
    learned: str | None = None


class Stretch(NamedTuple):
    """What is known of one sensor from `start` up to `end`. `reason` is None only while it was watched."""
    start: datetime
    end: datetime
    state: str
    reason: str | None = None

    @property
    def some(self) -> bool:
        return self.state == WATCHED


class SiteStretch(NamedTuple):
    """The same for several sensors: `some` says that at least one was watched, `missing` holds (sensor, state, reason)
    of each that was not. If no sensor was expected, that is (None, "unknown", "no_camera")."""
    start: datetime
    end: datetime
    state: str
    some: bool
    missing: tuple[tuple[Any, str, str | None], ...] = ()


@dataclass
class Times:
    """How long each state lasted in a period, as far as it was asked about."""
    watched: timedelta = timedelta(0)
    not_watched: timedelta = timedelta(0)
    unknown: timedelta = timedelta(0)
    some: timedelta = timedelta(0)  # at least one sensor was watched

    def add(self, s: Stretch | SiteStretch, length: timedelta) -> None:
        setattr(self, s.state, getattr(self, s.state) + length)
        if s.some:
            self.some += length

    @property
    def length(self) -> timedelta:
        return self.watched + self.not_watched + self.unknown

    @property
    def state(self) -> str:
        """The one state of the whole period, else "partly". Nothing is known of a period nobody asked about."""
        there = [name for name in (WATCHED, NOT_WATCHED, UNKNOWN) if getattr(self, name)]
        return UNKNOWN if not there else there[0] if len(there) == 1 else PARTLY

    def seconds(self) -> dict[str, int]:
        """Whole seconds. The sums are rounded, not the parts, so that the three times still add up to the length."""
        a, b, c = (round(t.total_seconds()) for t in (self.watched, self.watched + self.not_watched, self.length))
        return {"length_s": c, "watched_s": a, "not_watched_s": b - a, "unknown_s": c - b,
                "some_s": round(self.some.total_seconds())}


def _pieces(layers: Sequence[Sequence[Any]], since: datetime, until: datetime) -> Iterable[tuple]:
    """(start, end, what each layer says then, or None) for each piece of the period in which no layer changes. A layer
    is in order of time and does not overlap itself."""
    if since >= until:
        return
    cuts = {t for layer in layers for s in layer for t in (s.start, s.end) if since < t < until}
    at = [0] * len(layers)
    for a, b in pairwise(sorted(cuts | {since, until})):
        row = []
        for i, layer in enumerate(layers):
            while at[i] < len(layer) and layer[at[i]].end <= a:
                at[i] += 1
            row.append(layer[at[i]] if at[i] < len(layer) and layer[at[i]].start <= a else None)
        yield a, b, row


def joined(stretches: Iterable[Any]) -> list[Any]:
    """Neighbours that say the same become one stretch."""
    out: list[Any] = []
    for s in stretches:
        if out and out[-1].end == s.start and out[-1][2:] == s[2:]:
            out[-1] = out[-1]._replace(end=s.end)
        else:
            out.append(s)
    return out


def lay_over(stretches: Sequence[Stretch], spans: Spans, reason: str, state: str = UNKNOWN) -> list[Stretch]:
    """The stretches with `spans` replaced by one state and reason, for the reasons that come before all others. Time
    that no stretch covers stays that way."""
    if not stretches or not spans.spans:
        return list(stretches)
    top = [Stretch(a, b, state, reason) for a, b in spans.spans]
    return joined(Stretch(a, b, *(over or under)[2:])
                   for a, b, (under, over) in _pieces([stretches, top], stretches[0].start, stretches[-1].end)
                   if under)


def proofs(reports: Sequence[Report]) -> list[bool]:
    """Which reports, in order of arrival, show that the node's clock was right: those that came live. But in a backlog
    from a clock that is ahead, one stamp is the present by chance: a report proves nothing if one that was received
    with it or just after it is ahead."""
    out, ahead = [], None  # when the next report that is ahead was received
    for r in reversed(reports):
        if r.stamp - r.received > LIVE:
            ahead = r.received
        out.append(abs(r.received - r.stamp) <= LIVE and not (ahead and ahead - r.received <= LIVE))
    return out[::-1]


def _unproven(run: Sequence[tuple[Report, bool]]) -> int:
    """How many of a run's first reports no live report vouches for. One does so for all before it, unless the stamps
    jumped on the way: then the clock was set in between."""
    jumped = False
    for i, (r, proof) in enumerate(run):
        jumped = jumped or (i > 0 and not timedelta(0) <= r.stamp - run[i - 1][0].stamp <= GAP)
        if proof:
            return i if jumped else 0
    return len(run)


def unconfirmed(reports: Iterable[Report]) -> tuple[list[Report], Spans]:
    """The reports whose stamp can be believed, and the time that is uncertain because of the others.

    Reports are judged in order of arrival, run by run (a run begins with `started`). A run that began live is
    believed, also in a later backlog. Another one is believed if a live report follows without a gap, which is not so
    for a node that boots offline without a battery clock. A stamp ahead of its receipt is never believed.

    A wrong clock makes two stretches uncertain: the one its stamps name, which holds events that belong elsewhere, and
    the one it really ran in, from the last report that is believed to the next. What lies between them is not touched,
    or one boot with a clock months behind would blot out those months."""
    arrived = sorted(reports, key=lambda r: r.received)  # stable: those received together keep the order given
    runs: list[list[tuple[Report, bool]]] = []
    for r, proof in zip(arrived, proofs(arrived), strict=True):
        if r.started or not runs:
            runs.append([])
        runs[-1].append((r, proof))
    believed: list[Report] = []
    doubt: list[tuple[datetime, datetime]] = []
    known: datetime | None = None  # the latest stamp believed so far
    begun: datetime | None = None  # where the uncertain time that is still open began
    last: datetime | None = None  # the stamp before, if it was not believed and is of the same run
    for run in runs:
        unproven, last = _unproven(run), None
        for i, (r, _) in enumerate(run):
            if i < unproven or r.stamp - r.received > LIVE:
                begun = begun or known or r.stamp
                if last and r.stamp - last <= GAP:
                    doubt.append((last, r.stamp))
                last = r.stamp
                continue
            if begun:
                doubt.append((begun, r.stamp))
            begun = last = None
            known = max(known or r.stamp, r.stamp)
            believed.append(r)
    if begun:  # no report that can be believed has come since
        doubt.append((begun, _NEVER))
    return believed, Spans(doubt)


def _begun_by_fault(reports: Sequence[Report]) -> list[Report]:
    """The same reports, in order of time, with the faults that may have begun a run marked as `started` too. A node
    marks only the first healthy report of a run, so if a camera failed first after a boot, only the mark on the report
    that ends the fault tells that the process was down before it."""
    out, begun = list(reports), None  # the stamp of the marked report, while only its own fault lies in between
    for i in range(len(out) - 1, -1, -1):
        r = out[i]
        if r.started:
            begun = r.stamp
        elif begun and r.fault:
            out[i] = r._replace(started=True)
        elif r.stamp != begun:  # "recovered" has the stamp of the first healthy report
            begun = None
    return out


def _until_next(r: Report, after: Report | None, now: datetime) -> tuple[str, str | None]:
    """The state from one report to the next."""
    if r.state == "disabled":
        return NOT_WATCHED, "off"
    if r.state not in HEALTHY:  # said once, when the fault begins, so silence after it is no news
        return NOT_WATCHED, "failed"
    if after is None:
        return (WATCHED, None) if now - r.stamp <= GAP and not r.started else (UNKNOWN, "not_heard")
    if after.stamp - r.stamp > GAP:
        return NOT_WATCHED, "silent"
    if after.started:
        return NOT_WATCHED, "restarted"
    if r.started and after.state not in HEALTHY:  # a first report proves only that the process started
        return NOT_WATCHED, "off" if after.state == "disabled" else "failed"
    return WATCHED, None


def replay(reports: Iterable[Report], since: datetime, until: datetime, now: datetime,
           judge_clock: bool = True) -> list[Stretch]:
    """What the health reports of one sensor say about every instant from `since` to `until` (or `now`, if sooner).

    `reports` must reach back to one before the period that proves the clock (`proofs`), and on to one
    after it that does and is no fault, and hold every other report stamped or received between the earliest and the
    latest time (stamp or receipt) of those, and those received within `LIVE` after it that are ahead. Then the answer
    does not depend on where the period is cut, also with a wrong clock. If there is no such report on one side, it
    needs all that were stamped or received there, or those of some days if some came live only by chance. Time before
    the first report is "not_heard". `judge_clock` is False for simulated sensors, whose clock runs fast on purpose."""
    reports = list(reports)
    believed, doubt = unconfirmed(reports) if judge_clock else (reports, Spans())
    # of reports with one stamp (a node makes them in one pass) the one that claims the least has the last word
    believed.sort(key=lambda r: (r.stamp, r.state not in HEALTHY, r.started, r.state))
    believed = _begun_by_fault(believed)
    said: list[Stretch] = []
    begun, before = None, None  # joined here, because a year has 100,000 reports and few changes
    for r, after in pairwise([*believed, None]):
        says = _until_next(r, after, now)
        if says != before:
            if begun:
                said.append(Stretch(begun, r.stamp, *before))
            begun, before = r.stamp, says
    if begun:
        said.append(Stretch(begun, _NEVER, *before))
    whole = [Stretch(a, b, *(s[2:] if s else (UNKNOWN, "not_heard")))
             for a, b, (s,) in _pieces([said], since, min(until, now))]
    return lay_over(whole, doubt, "clock")


NOTED = ("dark", "blocked", "moved", "other_view")
SPEAKS = timedelta(minutes=75)  # they come every hour, so after this long nothing is known of the view any more
REACHES = timedelta(days=1)  # so long before its stamp a report can say that it had begun


def noted(reports: Iterable[ViewReport], watched: Spans) -> dict[str, list[tuple[datetime, datetime]]]:
    """When the view of a camera was not as it should be, by what was wrong (ADR-0035). A report speaks for the time it
    names before its stamp, and after it until the next one says otherwise, but not for long. Only within `watched`: of
    any other time something stronger is said already. It changes nothing in what `replay` says.

    `reports`: all that are stamped from `SPEAKS` before the period to `REACHES` after it, in any order."""
    said: dict[str, list[tuple[datetime, datetime]]] = {what: [] for what in NOTED}
    for r, after in pairwise([*sorted(reports, key=lambda r: (r.stamp, r.view)), None]):
        if r.view not in said:
            continue
        end = r.stamp + SPEAKS
        if after:  # the next one may know when this ended
            end = min(end, after.stamp if after.view == r.view else max(r.stamp, after.stamp - after.lasted))
        said[r.view].append((r.stamp - min(r.lasted, REACHES), end))
    out = {}
    for what, spans in said.items():
        if parts := [(a, b) for start, end in Spans(spans).spans for a, b in watched.clipped(start, end) if a < b]:
            out[what] = parts
    return out


def combine(per_sensor: Mapping[Hashable, Sequence[Stretch]], since: datetime, until: datetime) -> list[SiteStretch]:
    """The state of a total over several sensors: watched only while all of them were. A sensor counts only in the time
    its stretches cover, so leave out the time in which it was not expected."""
    out = []
    for a, b, row in _pieces(list(per_sensor.values()), since, until):
        there = [(sensor, s) for sensor, s in zip(per_sensor, row, strict=True) if s]
        missing = tuple((sensor, s.state, s.reason) for sensor, s in there if not s.some)
        if not there:
            missing = ((None, UNKNOWN, "no_camera"),)
        states = {state for _, state, _ in missing}
        state = NOT_WATCHED if NOT_WATCHED in states else UNKNOWN if states else WATCHED
        out.append(SiteStretch(a, b, state, any(s.some for _, s in there), missing))
    return joined(out)


def combine_totals(totals: Sequence[Sequence[SiteStretch]], since: datetime, until: datetime) -> list[SiteStretch]:
    """The same for several totals, each over its own sensors: watched only while all of them were."""
    out = []
    for a, b, row in _pieces(totals, since, until):
        states = {s.state for s in row if s}
        state = next((state for state in (NOT_WATCHED, UNKNOWN) if state in states), WATCHED)
        out.append(SiteStretch(a, b, state, any(s.some for s in row if s),
                               tuple(dict.fromkeys(m for s in row if s for m in s.missing))))
    return joined(out)


def _touching(stretches: Sequence[Any], starts: Sequence[datetime], start: datetime, end: datetime) -> Iterator[Any]:
    """Those that share time with [start, end). `starts`: when each begins."""
    return (s for s in stretches[max(0, bisect_right(starts, start) - 1):bisect_left(starts, end)] if s.end > start)


def over(stretches: Sequence[Stretch] | Sequence[SiteStretch],
         periods: Iterable[tuple[Hashable, datetime, datetime]]) -> dict[Hashable, Times]:
    """The times for each (key, start, end), such as a day. Only what the stretches cover is counted: today is as long
    as it has lasted."""
    starts = [s.start for s in stretches]
    out: dict[Hashable, Times] = {}
    for key, start, end in periods:
        times = out[key] = Times()
        for s in _touching(stretches, starts, start, end):
            times.add(s, min(s.end, end) - max(s.start, start))
    return out


def reasons_in(stretches: Sequence[SiteStretch],
               periods: Iterable[tuple[Hashable, datetime, datetime]]) -> dict[Hashable, set[str]]:
    """Why any sensor was not watched, or why that is not known, for each (key, start, end)."""
    starts = [s.start for s in stretches]
    return {key: {why for s in _touching(stretches, starts, start, end) for _, _, why in s.missing if why}
            for key, start, end in periods}


def hours_of_week(stretches: Iterable[Stretch] | Iterable[SiteStretch], tz: tzinfo) -> list[list[Times]]:
    """The times for each weekday (Monday first) and local hour. Each instant goes to the cell its local time names, as
    the counts do, so an hour that comes twice adds to its cell twice."""
    cells = [[Times() for _ in range(24)] for _ in range(7)]
    for s in stretches:
        at = s.start
        while at < s.end:
            local = at.astimezone(tz)
            end = at + HOUR - timedelta(minutes=local.minute, seconds=local.second, microseconds=local.microsecond)
            if (end - timedelta(microseconds=1)).astimezone(tz).utcoffset() != local.utcoffset():
                # the clocks change within the hour (St. John's, 00:01 until 2011): go on by the minute
                end = at + timedelta(minutes=1) - timedelta(seconds=local.second, microseconds=local.microsecond)
            end = min(end, s.end)
            cells[local.weekday()][local.hour].add(s, end - at)
            at = end
    return cells


def unwatched(stretches: Sequence[Stretch] | Sequence[SiteStretch]) -> Spans:
    """The time that was not watched, or of which that is not known: also all time that the stretches do not cover."""
    if not stretches:
        return Spans([(_ALWAYS, _NEVER)])
    return Spans([(_ALWAYS, stretches[0].start), *((s.start, s.end) for s in stretches if s.state != WATCHED),
                  (stretches[-1].end, _NEVER)])


def day_periods(days: Iterable[str], tz: tzinfo) -> list[tuple[str, datetime, datetime]]:
    """(day, start, end) of local days, for `over` and `left_out`."""
    dates = [(day, date.fromisoformat(day)) for day in days]
    return [(day, local_midnight(at, tz), local_midnight(at + timedelta(days=1), tz, until=True)) for day, at in dates]


def left_out(stretches: Sequence[Stretch] | Sequence[SiteStretch],
             periods: Iterable[tuple[Hashable, datetime, datetime]], *, days: bool = False) -> set[Hashable]:
    """The periods that must not be learned from or judged: an hour if any part of it was not watched, a day if more
    than 15 minutes were not, so that one restart does not cost a day. Time the stretches do not cover was not."""
    periods = list(periods)
    times, spare = over(stretches, periods), GAP if days else timedelta(0)
    return {key for key, start, end in periods if end - start - times[key].watched > spare}
