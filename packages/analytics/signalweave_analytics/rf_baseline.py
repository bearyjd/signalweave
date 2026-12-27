"""A learned RF baseline (rf-and-fleet-5, EXPERIMENTAL): is a band louder or quieter than usual for this hour?

Receive-only and summary-only: the input is the stored `rf.band_power` events (a band label and a few numbers per
reading), never samples, never a payload, never a transmitter identity. For each node, band and UTC hour of the day the
baseline is the median of the daily medians of `power_dbm` over the history (at least `MIN_DAYS` different days), with
the spread (median absolute deviation, never below `MIN_SPREAD_DB`) taken the same way. The newest hour of readings is
"unusual" when its median is more than `K` spreads and at least `MIN_DELTA_DB` away from the baseline. The text is a
fixed sentence with the band label and a whole number of decibels.

Each reading is compared with the cell of its own UTC hour. Readings flagged `overflow` or `rate_suspect` are left out,
and `uncalibrated` ones are only compared with other uncalibrated ones (a different scale). Readings taken while the node
was moving are left out too (ADR-0046).

Hours are UTC hours, said so in the text: local hours would move the cells twice a year in places with daylight saving.
Nothing here is measured against a radio: the numbers it works on are whatever the sensor reported (a simulated one
included: filter by provenance before calling). Judgement defaults, not tuned values; no accuracy or detection claim is
made, and the feature stays experimental until a real run is recorded in research/HARDWARE-BENCHMARKS.md.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Iterable

from signalweave_events import parse_ts

MIN_DAYS = 7  # distinct days behind one baseline cell
MIN_READINGS = 3  # readings in the newest hour
K = 4.0  # spreads
MIN_SPREAD_DB = 1.5
MIN_DELTA_DB = 6.0
UNTRUSTED_FLAGS = frozenset({"overflow", "rate_suspect"})  # readings with these never count, either side
TEXT = "Band {band} is about {delta} dB {direction} than usual for this hour (UTC)."
FIX = ("Nothing needs doing by itself. If the change is expected, ignore it; otherwise check what changed near the "
       "antenna. This is an experimental comparison against the node's own past readings, not a detector.")


def _mad(values: list[float]) -> float:
    m = median(values)
    return median(abs(v - m) for v in values)


def unusual_bands(events: Iterable[dict[str, Any]], now: datetime, *, min_days: int = MIN_DAYS) -> dict[str, Any]:
    """{"status": "not_enough_data" | "usual" | "unusual", "cells": n, "items": [...]} for the hour before `now`."""
    cells: dict[tuple, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))  # (node, band, hour) -> day
    newest: dict[tuple, list[float]] = defaultdict(list)
    since = now - timedelta(hours=1)
    before = since.replace(minute=0, second=0, microsecond=0)  # history ends before the hour the window starts in
    for e in events:
        if e["event_type"] != "rf.band_power":
            continue
        m = e["metadata"]
        if m.get("moving"):  # taken on the road: says nothing about the place the baseline is of
            continue
        power, band = m.get("power_dbm"), m.get("band")
        if not isinstance(power, (int, float)) or isinstance(power, bool) or not isinstance(band, str):
            continue
        t = parse_ts(e["timestamp"])
        if t > now:  # a reading stamped ahead of core's clock is not evidence about this hour
            continue
        flags = set((e.get("quality") or {}).get("flags") or ())
        if flags & UNTRUSTED_FLAGS:  # lost samples or doubtful rates: not evidence about the level
            continue
        # a calibrated and an uncalibrated level are different scales: never compared with each other
        key = (e["node_id"], band, "uncalibrated" in flags)
        if t > since:
            newest[key + (t.hour,)].append(float(power))  # each reading against the cell of its own UTC hour
        elif t < before:
            cells[key + (t.hour,)][t.date().isoformat()].append(float(power))
    items, ready = [], 0
    for key, now_values in sorted(newest.items()):
        days = cells.get(key)
        if not days or len(days) < min_days or len(now_values) < MIN_READINGS:
            continue
        ready += 1
        daily = [median(v) for v in days.values()]
        usual, spread = median(daily), max(MIN_SPREAD_DB, 1.4826 * _mad(daily))
        delta = median(now_values) - usual
        if abs(delta) >= max(MIN_DELTA_DB, K * spread):
            direction = "louder" if delta > 0 else "quieter"
            item = {"node": key[0], "band": key[1], "direction": direction, "delta_db": round(abs(delta)),
                    "text": TEXT.format(band=key[1], delta=round(abs(delta)), direction=direction), "fix": FIX}
            same = [i for i in items if (i["node"], i["band"]) == key[:2]]
            if not same:
                items.append(item)
            elif same[0]["delta_db"] < item["delta_db"]:  # one card per band: the larger change
                items[items.index(same[0])] = item
    return {"status": "unusual" if items else "usual" if ready else "not_enough_data", "cells": ready,
            "experimental": True, "items": items}
