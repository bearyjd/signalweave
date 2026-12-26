"""How much history each analytics feature has, against what it needs (the learning-progress card).

Pure functions of data the summary already computes. Dates are local calendar dates in the viewer's zone, and
"N days later" is calendar arithmetic on dates, never a count of 24-hour blocks, so a day with 23 or 25 hours
(daylight saving) changes nothing. Every text is a fixed template with numbers and dates filled in; no free text.

Days are counted as the detectors count them: a day with a camera outage, or not yet over, is a gap and does not
count. A day inside the covered range with no arrivals but a healthy camera counts (a quiet day is data).
"""
from __future__ import annotations

from datetime import date, timedelta, timezone, tzinfo
from typing import Any

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
TEMPLATES = {
    "anomaly_baseline": {
        "no_data": "Anomaly baseline: no history yet; the first result can come on {date} at the earliest.",
        "collecting": "Anomaly baseline: {collected} of {needed} same weekdays collected ({weekday}); "
                      "first result expected on {date} if no more data is missed.",
        "ready": "Anomaly baseline: ready for {ready} of 7 weekdays.",
    },
    "hour_of_week": {
        "no_data": "Hour-of-week baseline: no history yet; complete on {date} at the earliest.",
        "collecting": "Hour-of-week baseline: {ready} of 7 weekdays have their {needed} days "
                      "({cells} of 168 hours ready); complete on {date} if no more data is missed.",
        "partial": "Hour-of-week baseline: {cells} of 168 hours ready; a few hours need one more day "
                   "(a day with a clock change or a gap).",
        "ready": "Hour-of-week baseline: all 168 hours ready.",
    },
    "rain_comparison": {
        "no_data": "Rain comparison: no rain observations yet; it needs {needed} wet and {needed} dry days.",
        "collecting": "Rain comparison: {wet} wet and {dry} dry days collected, {needed} of each needed; "
                      "it depends on the weather.",
        "ready": "Rain comparison: {wet} wet and {dry} dry days collected.",
        "no_source": "Rain comparison: there is no real weather source, so it cannot complete on real data; "
                     "it needs weather observations (the simulated weather sensor is the only one).",
    },
}
# how to give a camera a vehicle detector, and what is said instead to someone who cannot run it (the API chooses)
DETECTOR_COMMAND = ("Switch it with: python3 scripts/pi_deploy.py sensor use <camera id> camera --set detector=yolox "
                    "--set model=<model file> --host <user@pi> (docs/INSTALL.md, Camera).")
DETECTOR_ASK = "An admin can set up a vehicle detector."
NEEDS_DETECTOR = ("{name}: needs a vehicle detector; the camera reports motion only, so no arrivals are counted. "
                  + DETECTOR_COMMAND)
NOT_SHOWN = "{name}: not possible while a place that this account was given cannot be shown."
NO_ZONE = "{name}: not possible, because this account was given no zone, and only there visits are counted."
NAMES = {"anomaly_baseline": "Anomaly baseline", "hour_of_week": "Hour-of-week baseline",
         "rain_comparison": "Rain comparison"}


def _occurrence(today: date, weekday: int, after: int) -> date:
    """The `after`-th (0 = first) date on or after `today` that falls on `weekday`."""
    return today + timedelta(days=(weekday - today.weekday()) % 7 + 7 * after)


def _text(feature: str, status: str, **values: Any) -> str:
    return TEMPLATES[feature][status].format(**{k: (v.isoformat() if isinstance(v, date) else v)
                                                 for k, v in values.items()})


def _hour_of_week_complete_on(daily: dict[str, int], skip: set[str], today: date, tz: tzinfo,
                              min_days: int) -> date | None:
    """The first date on which `hour_of_week_baseline` has all 168 cells, if every day from today on is complete.
    Found by running the real function with the covered range grown by whole days (quiet days inside it count, as
    in the baseline), so a clock change (a day without an hour needs one more day for that weekday) is judged by
    the baseline's own rule."""
    from .metrics import hour_of_week_baseline
    first = min([today.isoformat(), *daily])
    kept = {d for d in skip if d < today.isoformat()}
    for n in range(1, 7 * (min_days + 3) + 8):
        x = today + timedelta(n)
        base = hour_of_week_baseline([], tz, skip=kept | {x.isoformat()}, span=(first, x.isoformat()),
                                     min_days=min_days)
        if all(c is not None for row in base["all"] for c in row):
            return x
    return None


def learning_progress(*, daily: dict[str, int], skip: set[str], baseline: dict[str, Any],
                      weather: dict[str, Any] | None, today: date, min_history: int = 3,
                      min_days: int | None = None, tz: tzinfo = timezone.utc,
                      needs_detector: bool = False, real_only: bool = False, not_shown: bool = False,
                      no_zone: bool = False) -> dict[str, Any]:
    """`daily`: arrivals by local day (`arrivals_by_day`); `skip`: days that do not count (`incomplete_days`,
    which includes today); `baseline`: `hour_of_week_baseline` output; `weather`: `weather_effect_by_day` output;
    None for who is told nothing of the weather, and then there is no rain comparison;
    `today`: the viewer's local date; `tz`: the viewer's zone (a clock change moves the hour-of-week date).
    `min_history`/`min_days` are the detectors' settings. `needs_detector`: the cameras that feed the counts cannot
    emit vehicle events (motion detector); every feature then says so, with no date, because days with no arrivals
    from such a camera are not data. `real_only`: the view shows real data only; with no real weather
    observation the rain comparison then says there is no real weather source (no real adapter exists).
    `not_shown`: a place that the account was given cannot be shown, so that no day of it is ever complete.
    `no_zone`: it was given none, only lines or doors, or nothing."""
    min_days = min_history if min_days is None else min_days
    min_history = max(1, min_history)
    have = [0] * 7  # complete days collected per weekday
    for d in daily:
        if d not in skip:
            have[date.fromisoformat(d).weekday()] += 1
    gaps = sum(1 for d in daily if d in skip and date.fromisoformat(d) < today)
    empty = not daily

    # anomaly baseline: a day is judged once `min_history` earlier days of its weekday are complete; it is ready
    # as soon as one weekday is, and the weekday nearest to that is the one to report
    def first_judged(w: int) -> date:  # complete days arrive on o0, o1, ...; the day judged is the one after them
        return _occurrence(today, w, max(0, min_history - have[w]))

    ready_days = sum(1 for n in have if n >= min_history)
    best = min(range(7), key=lambda w: (first_judged(w), -have[w], w))
    if ready_days:
        status, text = "ready", _text("anomaly_baseline", "ready", ready=ready_days)
        first = None
    else:
        status = "no_data" if empty else "collecting"
        first = first_judged(best)
        text = _text("anomaly_baseline", status, collected=have[best], needed=min_history,
                     weekday=WEEKDAYS[best], date=first)
    anomaly = {"id": "anomaly_baseline", "status": status, "collected": have[best], "needed": min_history,
               "weekday": best, "ready_weekdays": ready_days, "first_result": first.isoformat() if first else None,
               "text": text}

    # hour-of-week: every weekday needs `min_days` days before its row is complete
    grid = baseline["all"]
    cells = sum(c is not None for row in grid for c in row)
    short = [w for w in range(7) if have[w] < min_days]
    done = max((_occurrence(today, w, min_days - have[w] - 1) for w in short), default=None)
    done = None if done is None else done + timedelta(days=1)  # usable once the last needed day is over
    if cells == 168:
        h_status = "ready"
    elif empty:
        h_status = "no_data"
    elif short:
        h_status = "collecting"
    else:
        h_status = "partial"  # every weekday has its days, but some hours were skipped (clock change, outage)
    if done is not None and h_status in ("no_data", "collecting"):
        done = _hour_of_week_complete_on(daily, skip, today, tz, min_days) or done
    hour = {"id": "hour_of_week", "status": h_status, "collected": 7 - len(short), "needed": min_days,
            "cells_ready": cells, "cells_total": 168,
            "complete_on": done.isoformat() if done and h_status in ("no_data", "collecting") else None,
            "text": _text("hour_of_week", h_status, ready=7 - len(short), needed=min_days, cells=cells, date=done)}

    features = [anomaly, hour]
    if weather is not None:
        wet, dry = weather["wet"]["days"], weather["dry"]["days"]
        r_status = "ready" if weather["enough_data"] else ("no_data" if not (wet or dry) else "collecting")
        if r_status == "no_data" and real_only:
            r_status = "no_source"
        features.append({"id": "rain_comparison", "status": r_status, "wet_days": wet, "dry_days": dry, "needed": 3,
                         "text": _text("rain_comparison", r_status, wet=wet, dry=dry, needed=3)})
    if needs_detector or not_shown or no_zone:
        status, text = (("no_zone", NO_ZONE) if no_zone else ("needs_detector", NEEDS_DETECTOR) if needs_detector
                        else ("not_shown", NOT_SHOWN))
        for f in features:
            f.update(status=status, text=text.format(name=NAMES[f["id"]]))
            for k in ("first_result", "complete_on"):
                if k in f:
                    f[k] = None
    return {"today": today.isoformat(), "gap_days": gaps, "complete_days_by_weekday": have,
            "needs_detector": needs_detector, "features": features}
