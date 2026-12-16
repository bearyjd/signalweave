"""Robust baseline + anomaly detection on daily counts.

Method: compare each day to the median/MAD of prior same-weekday values. Needs
`min_history` prior samples, otherwise the day is reported 'insufficient_data' instead of
guessing. Days flagged `incomplete` (sensor outage overlapped) are suppressed as false
positives rather than reported as drops.

Rain stratification: given `wet_days` ({day: wet}), a day is compared with prior same-weekday days of the
same stratum (wet or dry) when there are `min_history` of them, else with all prior same-weekday days; the
result says which (`stratum`: "wet", "dry" or "all"). A day with no rain observations uses "all".
"""
from __future__ import annotations

from datetime import date
from statistics import median
from typing import Any


def detect_anomalies(daily: dict[str, int], *, min_history: int = 3, threshold: float = 3.5,
                     incomplete_days: set[str] | None = None,
                     wet_days: dict[str, bool] | None = None) -> list[dict[str, Any]]:
    incomplete_days = incomplete_days or set()
    wet_days = wet_days or {}
    results = []
    days = sorted(daily)
    weekday = {d: date.fromisoformat(d).weekday() for d in days}  # parsed once, not once per pair of days
    min_history = max(1, min_history)  # no history is never a baseline (median of nothing)
    for d in days:
        wd = weekday[d]
        hist = [daily[p] for p in days  # outage days would teach the baseline that nothing happens
                if p < d and p not in incomplete_days and weekday[p] == wd]
        v = daily[d]
        stratum = "all"
        if d in wet_days:
            same = [daily[p] for p in days if p < d and p not in incomplete_days
                    and weekday[p] == wd and wet_days.get(p) is wet_days[d]]
            if len(same) >= min_history:
                hist, stratum = same, "wet" if wet_days[d] else "dry"
        if len(hist) < min_history:
            results.append({"day": d, "value": v, "status": "insufficient_data"})
            continue
        med = median(hist)
        mad = median(abs(x - med) for x in hist) or 1.0  # floor avoids divide-by-zero
        score = 0.6745 * (v - med) / mad  # modified z-score
        if abs(score) < threshold:
            status = "normal"
        elif d in incomplete_days:
            status = "suppressed_incomplete_data"
        else:
            status = "anomaly_high" if score > 0 else "anomaly_low"
        results.append({"day": d, "value": v, "baseline": med, "score": round(score, 2),
                        "status": status, "stratum": stratum})
    return results
