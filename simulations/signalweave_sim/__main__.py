"""python -m signalweave_sim [--days N] [--seed S] [--start YYYY-MM-DD] [--db PATH] [--export-jsonl PATH]

Without --start the data ends now (N whole days plus today so far), so the dashboard shows it as
current. With --start the run is fully reproducible.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone

from signalweave_analytics import arrivals_by_day, detect_anomalies, dwell_durations, incomplete_days

from .scenario import Scenario, run_scenario


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=2)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--start", help="first day, UTC")
    ap.add_argument("--db", default=":memory:")
    ap.add_argument("--export-jsonl")
    a = ap.parse_args()
    scenario = Scenario(seed=a.seed, days=a.days, db_path=a.db)
    if a.start:
        scenario.start = datetime.fromisoformat(a.start).replace(tzinfo=timezone.utc)
    else:
        scenario.end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        scenario.start = scenario.end.replace(hour=0, minute=0) - timedelta(days=a.days)
    r = run_scenario(scenario)
    evs = r.core.events()
    daily = arrivals_by_day(evs)
    skip = incomplete_days(evs, now=r.end)  # outages, and a day that is not over yet
    print(json.dumps({
        "counters": r.core.counters, "events_stored": len(evs), "arrivals_by_day": daily,
        "dwell_median_s": sorted(dwell_durations(evs))[len(dwell_durations(evs)) // 2]
        if dwell_durations(evs) else None,
        "anomalies": [x for x in detect_anomalies(daily, incomplete_days=skip)
                      if x["status"].startswith("anomaly")],
        "edge": {n: node.status()["backlog"] for n, node in r.nodes.items()},
    }, indent=2))
    if a.export_jsonl:
        with open(a.export_jsonl, "w") as f:
            for e in evs:
                f.write(json.dumps(e, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
