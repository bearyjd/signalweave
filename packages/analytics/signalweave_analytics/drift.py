"""Baseline drift (analytics-alerts-8, experimental): the last two weeks differ strongly from the history before them.

A baseline learned over weeks goes stale when the site changes (a camera moved or re-aimed, a different detector, a new
use of the street). This is a plain check on the daily arrival counts the anomaly baseline already uses, not a model:
for the last 14 usable days, add up the median of the same weekday in the history before them (the "expected"
total), add up what was counted (the "actual" total) and report drift when both of the two last weeks are off by
the same share, in the same direction. The text is a fixed sentence with two numbers; nothing a node wrote reaches it.

Days are local calendar dates (the keys of `arrivals_by_day`); every window is calendar arithmetic on dates, so a day
of 23 or 25 hours changes nothing. `skip` days (a gap, today) are left out of both sides: a gap is not
evidence. Not enough history is "not enough data", never a guess. Drift is not computed per hour and does not say which
change caused it; it says only that the baseline's history may no longer describe the site.
"""
from __future__ import annotations

from datetime import date, timedelta
from statistics import median
from typing import Any

RECENT_DAYS = 14
MIN_HISTORY_DAYS = 28
MIN_RECENT_DAYS = 10  # of the 14, after leaving out gaps; each half needs at least 4
MIN_WEEKDAY_DAYS = 3  # history days of one weekday needed to call its median a baseline
SHARE = 0.5  # off by this share of what was expected
MAX_STALE_DAYS = 2  # the newest usable day may be at most this many days before `today`
MIN_DIFF = 20  # and by at least this many arrivals over the two weeks (a quiet street is not drifting)
TEXT = ("The usual-hours baseline may be out of date: on the {days} days without a gap in the last two weeks {actual} "
        "arrivals were counted, where the history before them would suggest about {expected}.")
FIX = ("If the camera, its view or its detector was changed, or the site really changed, the baseline catches up by "
       "itself as new weeks are counted; if nothing changed, check that the camera still sees the same scene.")


def baseline_drift(daily: dict[str, int], skip: set[str] | None = None, *, recent_days: int = RECENT_DAYS,
                   min_history: int = MIN_HISTORY_DAYS, share: float = SHARE, min_diff: int = MIN_DIFF,
                   today: date | None = None) -> dict[str, Any]:
    """{"status": "not_enough_data" | "steady" | "drift", ...}; a drift also has direction, expected,
    actual, text and fix."""
    skip = skip or set()
    # `today` (a local date): data that stopped long ago says nothing about "the last two weeks"; a silent camera is
    # a different problem that the node and camera items already report
    days = sorted(d for d in daily if d not in skip)
    if not days or today is not None and (today - date.fromisoformat(days[-1])).days > MAX_STALE_DAYS:
        return {"status": "not_enough_data"}
    last = date.fromisoformat(max(daily))  # the newest day covered; today is in `skip`, so it is not used
    start = last - timedelta(days=recent_days - 1)
    split = start + timedelta(days=recent_days // 2)
    history = [d for d in days if date.fromisoformat(d) < start]
    recent = [d for d in days if date.fromisoformat(d) >= start]
    if len(history) < min_history or len(recent) < MIN_RECENT_DAYS:
        return {"status": "not_enough_data"}
    by_weekday: dict[int, list[int]] = {}
    for d in history:
        by_weekday.setdefault(date.fromisoformat(d).weekday(), []).append(daily[d])
    base = {wd: median(v) for wd, v in by_weekday.items() if len(v) >= MIN_WEEKDAY_DAYS}
    halves: list[tuple[float, int]] = [(0.0, 0), (0.0, 0)]
    used = [0, 0]
    for d in recent:
        day = date.fromisoformat(d)
        if day.weekday() not in base:
            continue
        i = day >= split
        halves[i] = (halves[i][0] + base[day.weekday()], halves[i][1] + daily[d])
        used[i] += 1
    if min(used) < 4:
        return {"status": "not_enough_data"}
    signs = {1 if actual > exp else -1 for exp, actual in halves if abs(actual - exp) >= max(min_diff / 2, share * exp)}
    expected, actual = round(sum(e for e, _ in halves)), sum(a for _, a in halves)
    if len(signs) == 1 and all(abs(a - e) >= max(min_diff / 2, share * e) for e, a in halves):
        return {"status": "drift", "direction": "higher" if signs == {1} else "lower", "expected": expected,
                "actual": actual, "text": TEXT.format(days=sum(used), actual=actual, expected=expected),
                "fix": FIX}
    return {"status": "steady", "expected": expected, "actual": actual}
