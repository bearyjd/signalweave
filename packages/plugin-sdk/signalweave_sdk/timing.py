"""Interval arithmetic that survives wall-clock steps (NTP corrections, a Pi without an RTC)."""
from __future__ import annotations

from datetime import datetime


def seconds_since(now: datetime, then: datetime | None) -> float:
    """Elapsed seconds; infinite if there is no earlier time or the clock has stepped backwards,
    so that periodic work resumes at once instead of stalling until the clock catches up."""
    if then is None:
        return float("inf")
    d = (now - then).total_seconds()
    return float("inf") if d < -1 else max(d, 0.0)


def not_after(then: datetime | None, now: datetime) -> datetime | None:
    """For "how long has it been quiet" timers: after a backward clock step, restart from now."""
    return now if then is not None and then > now else then
