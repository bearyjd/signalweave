"""Stretches of time in which data cannot be trusted (a camera down or silent), and the test an hour of the day
is judged by. One place for the rule, so the baseline, the hourly check and the digest cannot disagree."""
from __future__ import annotations

from bisect import bisect_left
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Iterable

HOUR = timedelta(hours=1)

RULE = ("An hour is incomplete when a camera reported failure, or sent no report for more than 30 minutes, during "
        "any part of it. An incomplete hour is never called unusual, and it is left out of the typical values "
        "(the other hours of that day still count).")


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


def local_midnight(day: date, tz: tzinfo) -> datetime:
    """The UTC instant a local day starts, so that a day is [local_midnight(day), local_midnight(day + 1)): 23 or 25
    hours when the clocks change. Where midnight itself is skipped, the day starts at the change."""
    return datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(timezone.utc)


def local_hour_span(day: date, hour: int, tz: tzinfo) -> tuple[datetime, datetime] | None:
    """The UTC instants an hour of a local day starts and ends (its first pass if it happens twice), or None if the
    hour does not exist (spring forward)."""
    naive = datetime(day.year, day.month, day.day, hour)
    start = naive.replace(tzinfo=tz).astimezone(timezone.utc)
    if start.astimezone(tz).replace(tzinfo=None) != naive:
        return None
    return start, start + HOUR
