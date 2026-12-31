"""Offline M3 rehearsal of two synthetic SummaryAdapters. No receiver or hardware access."""
import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / p) for p in ("packages/event-schema", "packages/plugin-sdk", "adapters/sdr")]

from signalweave_adapter_sdr.summary import SummaryAdapter  # noqa: E402
from signalweave_events import format_ts  # noqa: E402

START = datetime(2026, 12, 29, 8, tzinfo=timezone.utc)
HOURS = 8
CADENCE = timedelta(minutes=1)
NORMAL = dict(band="test", calibrated=True, power=-75, floor=-89, occupancy=0.3)
FAULTS = {5: ("overflow", {"overflow": True}), 15: ("rate_suspect", {"suspect": True}),
          25: ("uncalibrated", {"calibrated": False})}
OFFSETS = {35: -16, 36: 1}


def check(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def availability(start, slots, observed, causes):
    """Count scheduled summary slots, never infer continuous reception between readings."""
    intervals = []
    missing = 0
    for tick in range(slots):
        at = start + tick * CADENCE
        if at in observed:
            continue
        missing += 1
        if not intervals or intervals[-1]["until_exclusive"] != format_ts(at):
            intervals.append({"since": format_ts(at), "slot_causes": []})
        gap = intervals[-1]
        gap["slot_causes"].append(causes.get(at, "no_summary"))
        gap["until_exclusive"] = format_ts(at + CADENCE)
    check(len(observed) + missing == slots, "Summary outside scheduled slots")
    return {"expected_slots": slots, "usable_slots": len(observed), "missing_slots": missing,
            "longest_gap_slots": max((len(g["slot_causes"]) for g in intervals), default=0),
            "missing_intervals": intervals}


def replay():
    mobile = SummaryAdapter("summary", "pico", synthetic=True)
    home = SummaryAdapter("summary", "home", synthetic=True)
    mobile.start()
    home.start()
    counts, drops = Counter(), Counter()
    interruptions = []
    observed = {"home": set(), "pico": set()}
    causes = {}
    slots = timedelta(hours=HOURS) // CADENCE
    peak_batch = peak_queued = 0
    try:
        for tick in range(slots):
            now = START + tick * CADENCE
            minute = tick % 60
            fault, changes = FAULTS.get(minute, (None, {}))
            reading = NORMAL | changes
            if minute == 40:
                reading["occupancy"] = 1.1
            # No polling during the burst. Stop once per hour with one pending item.
            attempts = 70 if minute == 45 else 1
            offered_at = now + timedelta(seconds=OFFSETS.get(minute, 0))
            mobile.set_moving(minute < 30)
            before = mobile.dropped
            queued = 0
            for index in range(attempts):
                accepted = mobile.offer(offered_at, f"pico-{tick}-{index}", **reading)
                check(accepted == (minute != 40 and index < 64), "Unexpected summary admission")
                queued += int(accepted)
            counts["offered"] += attempts
            peak_queued = max(peak_queued, queued)
            if minute == 50:
                mobile.stop()
            # The independent source must still work during a full queue or a stopped adapter.
            check(home.offer(now, f"home-{tick:04d}", **NORMAL), "Home offer refused")
            normal = home.poll(now)
            check(len(normal) == 1 and normal[0].event_id == f"home-{tick:04d}" and home.ready
                  and normal[0].node_id == "home" and normal[0].event_type == "rf.band_power"
                  and "moving" not in normal[0].metadata, "Home input disrupted")
            check(normal[0].timestamp == format_ts(now) and normal[0].provenance["synthetic"] is True
                  and not normal[0].quality["flags"], "Unexpected home timestamp or quality")
            observed["home"].add(now)
            counts["home_readings"] += 1
            if minute == 50:
                mobile.start()

            emitted = 0
            for _ in range(4 if minute == 45 else 1):
                batch = mobile.poll(now)
                peak_batch = max(peak_batch, len(batch))
                check(len(batch) <= 16, "Poll bound exceeded")
                for event in batch:
                    check(event.node_id == "pico" and event.event_id == f"pico-{tick}-{emitted}"
                          and event.provenance["synthetic"] is True, "Unexpected source or order")
                    check(event.timestamp == format_ts(now), "Unexpected portable timestamp")
                    emitted += 1
                    if fault:
                        check(event.event_type == "sensor.health" and event.metadata == {"state": "degraded"}
                              and event.quality == {"score": 0, "flags": [fault]}, "Invalid reading leaked")
                        counts["diagnostics"] += 1
                    else:
                        check(event.event_type == "rf.band_power" and not event.quality["flags"]
                              and event.metadata.get("moving", False) == (minute < 30), "Bad aggregate")
                        observed["pico"].add(now)
                        counts["readings"] += 1

            reason = {35: "stale", 36: "future", 40: "invalid_input", 45: "queue_full", 50: "restart"}.get(minute)
            lost = mobile.dropped - before
            rejected = int(minute == 40)  # Malformed offers never enter the queue or increment dropped.
            counts["rejected"] += rejected
            expected_lost = 6 if minute == 45 else int(minute in (35, 36, 50))
            check(emitted + rejected + lost == attempts and lost == expected_lost,
                  "Unaccounted summary loss")
            check(mobile.ready == bool(emitted and not fault) and mobile.fault_pending == bool(fault),
                  "Unexpected readiness")
            if lost:
                drops[reason] += lost
            if fault or reason:
                causes[now] = fault or reason
                interruptions.append(dict(at=format_ts(now), reason=fault or reason, dropped=lost,
                                          rejected=rejected, usable=emitted if not fault else 0))
            if minute in (6, 16, 26, 37, 41, 46, 51):
                check(mobile.ready, "Normal input did not recover")
                counts["recoveries"] += 1
    finally:
        mobile.stop()
        home.stop()
    check(home.dropped == 0 and mobile.dropped == sum(drops.values()), "Unaccounted backlog")
    return dict(provenance={"synthetic": True}, hardware_tested=False, start_utc=format_ts(START),
                until_utc=format_ts(START + timedelta(hours=HOURS)), cadence_seconds=int(CADENCE.total_seconds()),
                summary_availability={
                    "home": availability(START, slots, observed["home"], {}),
                    "pico": availability(START, slots, observed["pico"], causes),
                },
                peak_queued=peak_queued, peak_poll=peak_batch, dropped=mobile.dropped, drops_by_reason=dict(drops),
                interruptions=interruptions, **counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new output directory")
    args = parser.parse_args()
    try:
        args.out.mkdir(mode=0o700)
    except FileExistsError:
        parser.error("choose a new output directory")
    path = args.out / "report.json"
    path.write_text(json.dumps(replay(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Synthetic adapter rehearsal only. Hardware untested. {path}")


if __name__ == "__main__":
    main()
