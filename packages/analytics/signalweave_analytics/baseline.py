"""Robust baseline + anomaly detection on daily counts.

Method: compare each day to the median/MAD of prior same-weekday values. Needs
`min_history` prior samples, otherwise the day is reported 'insufficient_data' instead of
guessing. Days flagged `incomplete` (sensor outage overlapped) are suppressed as false
positives rather than reported as drops.
"""
from __future__ import annotations

from datetime import date
from statistics import median
from typing import Any


def detect_anomalies(daily: dict[str, int], *, min_history: int = 3, threshold: float = 3.5,
                     incomplete_days: set[str] | None = None) -> list[dict[str, Any]]:
    incomplete_days = incomplete_days or set()
    results = []
    days = sorted(daily)
    for d in days:
        wd = date.fromisoformat(d).weekday()
        hist = [daily[p] for p in days  # outage days would teach the baseline that nothing happens
                if p < d and p not in incomplete_days and date.fromisoformat(p).weekday() == wd]
        v = daily[d]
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
                        "status": status})
    return results
