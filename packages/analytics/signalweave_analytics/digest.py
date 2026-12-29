"""The daily digest and the hour-by-hour check behind it: pure functions over event dicts, fixed-template texts only.

The last `hours` complete local hours are each compared with the same hour of the week on earlier days (median and
MAD of the arrivals, as `detect_anomalies` does for days). An hour that was not watched throughout (spans.RULE)
is `incomplete`: it is never called unusual and never enters another hour's history. No delivery: this only computes.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone, tzinfo
from statistics import median
from typing import Any, Iterable, Mapping, Sequence

from signalweave_events import format_ts, parse_ts

from .metrics import dwell_durations, first_entries
from .progress import DETECTOR_COMMAND
from .spans import (
    HOUR,
    LEFT_OUT_RULE,
    RULE,
    WATCHED,
    SiteStretch,
    Spans,
    Stretch,
    local_hour_span,
    over,
    unwatched,
)

Ev = dict[str, Any]
ARRIVAL = "vision.vehicle.entered"


def hour_floor(now: datetime, tz: tzinfo) -> datetime:
    """The latest start of a local hour at or before `now`, as UTC. Goes by the zone's offset at `now`, so it needs
    no wall-clock arithmetic across a clock change (an offset that changes mid-hour, as at Lord Howe, is not
    handled)."""
    one = timedelta(microseconds=1)
    off = now.astimezone(tz).utcoffset() or timedelta(0)
    into = ((now - datetime(1970, 1, 1, tzinfo=timezone.utc) + off) // one) % (HOUR // one)  # exact integers
    return (now - timedelta(microseconds=into)).astimezone(timezone.utc)


def moment(t: datetime, tz: tzinfo) -> str:
    """A time for a sentence: in the zone, with its offset, so that a repeated hour is not ambiguous."""
    local = t.astimezone(tz)
    if str(tz) == "UTC":
        return format_ts(t)
    return local.isoformat(" ", "minutes")


def hour_counts(events: Iterable[Ev], tz: tzinfo, event_type: str = ARRIVAL) -> Counter[tuple[str, int]]:
    """Arrivals per (local day, local hour), one visit once per hour however many zones it crossed; the second pass
    of a repeated hour (fall back) is not counted, so the hour holds one hour of arrivals."""
    per: Counter[tuple[str, int]] = Counter()
    counted: set[tuple] = set()
    for e in events:
        if e["event_type"] != event_type:
            continue
        t = parse_ts(e["timestamp"]).astimezone(tz)
        if t.fold:
            continue
        visit = (e.get("node_id"), e["metadata"].get("track_id") or e.get("event_id"), t.date(), t.hour)
        if visit not in counted:
            counted.add(visit)
            per[t.date().isoformat(), t.hour] += 1
    return per


def judge(value: int, history: list[int], threshold: float) -> dict[str, Any]:
    med = median(history)
    mad = median(abs(x - med) for x in history) or 1.0  # as detect_anomalies: a floor against dividing by zero
    score = 0.6745 * (value - med) / mad
    half = threshold * mad / 0.6745
    status = "normal" if abs(score) < threshold else "unusual_high" if score > 0 else "unusual_low"
    return {"status": status, "expected": [round(max(0.0, med - half), 1), round(med + half, 1)], "typical": med}


def hour_report(events: list[Ev], tz: tzinfo, *, start: datetime, hours: int, spans: Spans, first_day: date | None,
                min_days: int = 3, threshold: float = 3.5) -> list[dict[str, Any]]:
    """One entry per hour from `start` (a local hour start, UTC): its arrivals and a verdict: `incomplete`
    (touches `spans`, so not judged), `insufficient_data` (fewer than `min_days` earlier same-weekday days), or
    `normal`, `unusual_high`, `unusual_low` with the expected range."""
    per = hour_counts(events, tz)
    window: Counter[int] = Counter()
    seen: set[tuple] = set()
    end = start + hours * HOUR
    for e in events:
        t = parse_ts(e["timestamp"])
        if e["event_type"] == ARRIVAL and start <= t < end:
            k = int((t - start) // HOUR)
            visit = (e.get("node_id"), e["metadata"].get("track_id") or e.get("event_id"), k)
            if visit not in seen:
                seen.add(visit)
                window[k] += 1
    out = []
    for k in range(hours):
        u = start + k * HOUR
        local = u.astimezone(tz)
        entry: dict[str, Any] = {"start": format_ts(u), "local": f"{local:%Y-%m-%d %H:00}", "count": window[k]}
        if spans.hits(u, u + HOUR):
            entry["status"] = "incomplete"
        else:
            history: list[int] = []
            day = first_day
            while day is not None and day < local.date():
                if day.weekday() == local.weekday():
                    hs = local_hour_span(day, local.hour, tz)
                    if hs is not None and not spans.hits(*hs):
                        history.append(per[day.isoformat(), local.hour])
                day += timedelta(1)
            entry |= judge(entry["count"], history, threshold) if len(history) >= max(1, min_days) \
                else {"status": "insufficient_data"}
        out.append(entry)
    return out


def _no_gap(losses: Sequence[Mapping[str, Any]]) -> str:
    """`losses`: {node_id, lost, damaged}, as operators are given them. Which hours they belong to is not known."""
    if not losses:
        return "No gap over 15 minutes known."
    said = ", ".join(f"{x['node_id']} lost {x['lost']} events" if x["lost"] else
                     f"the store of {x['node_id']} was damaged" for x in losses)
    return f"No gap over 15 minutes known, but {said}. The real number may be higher."


def build_digest(events: list[Ev], tz: tzinfo, *, now: datetime, site: Sequence[SiteStretch],
                 sensors: Mapping[tuple[str, str], Sequence[Stretch]], first_day: date | None,
                 losses: Sequence[Mapping[str, Any]] = (), hours: int = 24, min_days: int = 3,
                 threshold: float = 3.5, limited: bool = False, unseen: bool = False,
                 no_zone: bool = False) -> dict[str, Any]:
    """The summary of the last `hours` complete local hours. `events`: vision events from at least the history window;
    `site` and `sensors` ((node, sensor) -> stretches): what was watched in that time, all together and each.
    `limited`: for an account that sees only some places (ADR-0041); `unseen` and `no_zone` as in core's `Coverage`."""
    end = hour_floor(now, tz)
    start = end - hours * HOUR
    report = hour_report(events, tz, start=start, hours=hours, spans=unwatched(site), first_day=first_day,
                         min_days=min_days, threshold=threshold)
    counts = Counter(h["status"] for h in report)
    vision = [e for e in events if e["event_type"].startswith("vision.") and start <= parse_ts(e["timestamp"]) < end]
    dwell = dwell_durations(vision)
    each_hour = [(k, start + k * HOUR, start + (k + 1) * HOUR) for k in range(hours)]
    gaps = []
    for (node, sensor), stretches in sorted(sensors.items()):
        mine = Spans((s.start, s.end) for s in stretches if s.state != WATCHED)
        bad = sum(mine.hits(a, b) for _, a, b in each_hour)
        if bad:
            gaps.append({"node_id": node, "sensor_id": sensor, "incomplete_hours": bad,
                         "minutes": round(sum((b - a).total_seconds() for a, b in mine.clipped(start, end)) / 60)})
    # not the sum of the hours: a visit that enters another zone in a later hour is in both of those
    arrivals = sum(start <= t.astimezone(timezone.utc) < end for t in first_entries(events, tz))
    watched_hours = sum(t.some > timedelta(0) for t in over(site, each_hour).values())
    unusual = [h for h in report if h["status"].startswith("unusual")]
    high = sum(h["status"] == "unusual_high" for h in unusual)
    period = f"the {hours} hours from {moment(start, tz)} to {moment(end, tz)}"
    lines = [f"Arrivals: {arrivals} in {period}." if arrivals or watched_hours else
             f"Arrivals: not counted for {period}: this account was given no zone, and only there visits are counted."
             if no_zone else f"Arrivals: not known for {period}: " + (
                 "a place cannot be shown." if unseen else "no camera is known to have been watching.")]
    if unseen:
        lines.append("A place that this account was given cannot be shown now, so nothing here is complete.")
    lines.append(f"Typical stay: {round(median(dwell) / 60, 1)} minutes over {len(dwell)} visits." if dwell
                 else "Typical stay: no completed visit to time.")
    lines.append(f"Unusual hours: {'not known' if limited and not watched_hours else 'none'}." if not unusual else
                 f"Unusual hours: {len(unusual)} ({high} busier, {len(unusual) - high} quieter than usual).")
    if not no_zone:
        lines.append("Hours not judged because not every camera is known to have been watching: "
                     f"{counts['incomplete']}. They are left out of the typical values." if counts["incomplete"]
                     else _no_gap(losses))
    if counts["insufficient_data"]:
        lines.append(f"Hours with too little history to judge: {counts['insufficient_data']}.")
    if gaps:
        lines.append("Sensors with gaps: " + ", ".join(f"{g['node_id']}/{g['sensor_id']} ({g['minutes']} min)"
                                                       for g in gaps) + ".")
    return {"window": {"start": format_ts(start), "end": format_ts(end), "hours": hours, "timezone": str(tz)},
            "arrivals": arrivals, "camera_report_hours": watched_hours,
            "visits": len(dwell), "dwell_median_s": median(dwell) if dwell else None,
            "hours": report, "counts": {k: counts[k] for k in
                                        ("normal", "unusual_high", "unusual_low", "incomplete", "insufficient_data")},
            "unusual": unusual, "gaps": gaps, "rule": f"{RULE} {LEFT_OUT_RULE}", "lines": lines}


VIEW_SAYS = {"blocked": "blocked or turned to a plain view", "moved": "moved", "other_view": "not as before"}


def view_lines(notes: Sequence[Any], tz: tzinfo, most: int = 3, *, by_hour: bool = False) -> list[str]:
    """`notes`: `Coverage.notes`, newest first. A line for the dark, which
    is every night in some yards, and one for the rest. `by_hour`: their times are."""
    out, hour = [], " (to the hour)" if by_hour else ""
    for dark, text in ((False, f"Views that may not have been right, so that counts may be wrong{hour}: "),
                       (True, f"Too dark for a camera to see{hour}: ")):
        mine = [n for n in notes if (n.what == "dark") == dark]
        said = [f"{', '.join('/'.join(key) for key in n.sensors)}{'' if dark else f' {VIEW_SAYS[n.what]}'} from "
                f"{moment(n.start, tz)} to {moment(n.end, tz)}" for n in mine[:most]]
        more = f"; and {len(mine) - most} more" if len(mine) > most else ""
        out += [f"{text}{'; '.join(said)}{more}."] if mine else []
    return out


NOT_MEASURED = ("not measured: the camera reports motion only, so no arrivals are counted. "
                + DETECTOR_COMMAND)


def not_measured_digest(tz: tzinfo, *, now: datetime, hours: int = 24) -> dict[str, Any]:
    """The digest of a source whose cameras cannot emit vehicle events: the same shape as `build_digest`, with no
    count, no verdict and no dwell. A zero here would be a claim the sensor cannot make."""
    end = hour_floor(now, tz)
    start = end - hours * HOUR
    rows = [{"start": format_ts(h), "local": h.astimezone(tz).strftime("%Y-%m-%d %H:00"), "count": None,
             "status": "not_measured", "expected": None} for h in (start + k * HOUR for k in range(hours))]
    return {"window": {"start": format_ts(start), "end": format_ts(end), "hours": hours, "timezone": str(tz)},
            "arrivals": None, "camera_report_hours": 0, "visits": 0, "dwell_median_s": None, "hours": rows,
            "counts": {k: 0 for k in ("normal", "unusual_high", "unusual_low", "incomplete", "insufficient_data")},
            "unusual": [], "gaps": [], "rule": f"{RULE} {LEFT_OUT_RULE}",
            "lines": [f"Arrivals, typical stay and unusual hours: {NOT_MEASURED}"]}
