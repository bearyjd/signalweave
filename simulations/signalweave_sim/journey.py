"""Frozen synthetic journey with local restart and a lost acknowledgement."""
import json
import sqlite3
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

from signalweave_adapter_sdr.summary import SummaryAdapter
from signalweave_analytics.journey import Journey, enrolled_episodes
from signalweave_analytics.metrics import hour_of_week_baseline
from signalweave_analytics.portable import HomeZone, PortableGPS
from signalweave_analytics.spans import Spans
from signalweave_core import CoreService
from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
from signalweave_edge.spool import Spool
from signalweave_events import format_ts, make_event, parse_ts, validate_event
from signalweave_events.privacy import violation
from signalweave_sdk import seconds_since

START = datetime(2026, 12, 29, 14, tzinfo=timezone.utc)


def home_baseline():
    """Independent simulated camera history with known coverage, separate from trip journals."""
    weeks = [START - timedelta(weeks=i) for i in range(4, 0, -1)]
    events = []
    for day, count in zip(weeks, (1, 2, 3, 9), strict=True):
        for hour in (14, 15):
            for minute in range(count):
                when = day.replace(hour=hour, minute=minute)
                event = make_event(node_id="home", sensor_id="gate", when=when, adapter="replay",
                                   event_type="vision.vehicle.entered", synthetic=True,
                                   event_id=str(uuid5(NAMESPACE_URL, "gate/" + format_ts(when))),
                                   metadata={"track_id": f"v{len(events)}", "category": "car"}).to_dict()
                if validate_event(event) or violation(event):
                    raise ValueError("Invalid synthetic arrival")
                events.append(event)
    span = tuple((START.date() - timedelta(days=n)).isoformat() for n in (30, 1))
    result = hour_of_week_baseline(
        events, span=span,
        incidents=Spans([(weeks[-1] + timedelta(minutes=50), weeks[-1] + timedelta(minutes=70))]),
        outages=Spans([(weeks[1].replace(hour=15), weeks[1].replace(hour=16))]))
    weekday = START.weekday()
    return {"provenance": {"synthetic": True}, "span": span, "min_days": result["min_days"],
            "possible": result["days"]["all"][weekday],
            "hours": [{"hour": h, "median": result["all"][weekday][h],
                       "eligible": result["cell_days"]["all"][weekday][h],
                       "outages": result["outage_hours"]["all"][weekday][h],
                       "incidents": result["incident_hours"]["all"][weekday][h]} for h in (14, 15)]}


def open_journal(path):
    journal = sqlite3.connect(path)
    journal.execute("CREATE TABLE IF NOT EXISTS reports(source TEXT PRIMARY KEY, body TEXT NOT NULL)")
    journal.execute("CREATE TABLE IF NOT EXISTS checkpoint(id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)")
    return journal


def checkpoint(journal, trip, source=None):
    """Commit before acknowledging a mark. One SQLite transaction covers both tables."""
    state = asdict(replace(trip, reports={}))
    with journal:
        if source is not None and source in trip.reports:
            journal.execute("INSERT OR IGNORE INTO reports VALUES (?,?)", (source, json.dumps(trip.reports[source])))
        journal.execute("INSERT OR REPLACE INTO checkpoint VALUES (1,?)", (json.dumps(state),))


def restore(journal):
    state, = journal.execute("SELECT body FROM checkpoint WHERE id=1").fetchone()
    trip = Journey(**json.loads(state))
    trip.reports = {k: json.loads(v) for k, v in journal.execute("SELECT * FROM reports ORDER BY rowid")}
    return trip


def run(root: Path, concerns=True, *, capture=None):
    core = CoreService()
    spool = Spool(str(root / "edge.db"))
    trip = Journey()
    receiver = SummaryAdapter("receiver", "pico", synthetic=True)
    receiver.start()
    policies = {n: PrivacyFilter(PrivacyPolicy(), n) for n in ("home", "pico")}

    def emit(node, sensor, kind, meta, flags=None):
        event = make_event(node_id=node, sensor_id=sensor, when=now, event_type=kind, adapter="replay",
                           event_id=uuid5(NAMESPACE_URL, f"trip/{node}/{sensor}/{at}").hex,
                           metadata=meta, quality_flags=flags, synthetic=True, privacy_class="sensitive")
        deliver(event)

    def deliver(event):
        node = event.node_id
        if validate_event(event.to_dict()) or policies[node].apply([event], now) != [event]:
            raise ValueError("invalid fixture")
        if node == "home":
            if core.ingest(json.dumps(event.to_dict()), now, source_node=node) != "accepted":
                raise RuntimeError("home event rejected")
        else:
            spool.enqueue(event)

    # Private reports use a separate local journal. They never enter household history.
    journal = open_journal(root / "reports.db")
    zone = HomeZone(0, 0, 50)
    gps = PortableGPS(trip, zone=zone)
    longitude = 0.0
    for at in range(0, 1221, 10):
        now = START + timedelta(seconds=at)
        moving = any(a <= at < b for a, b in ((30, 100), (130, 220), (350, 430), (560, 620)))
        if moving:
            longitude += 0.00072 if at < 350 else -0.00072 * 16 / 14
        gap = 140 <= at <= 170
        speed = (8 if at < 350 else 8 * 16 / 14) if moving else 0.2
        emit("pico", "gps", "gps.fix", {"fix": "none"} if gap else {"fix": "3d", "moving": moving},
             ["no_fix"] if gap else [])
        tpv = {"class": "TPV", "mode": 1 if gap else 3, "time": format_ts(now), "eph": 5,
               "speed": speed, "lat": 0.0, "lon": longitude, "provenance": {"synthetic": True}}
        gps.observe(tpv, now, at)
        if at in (50, 60, 120, 410):
            emit("pico", "equipment", "presence.enrolled_device", {"enrollment_ref": "kit", "present": at != 120})
        if at == 320:
            emit("home", "gate", "contact.state", {"name": "gate", "open": True})
        if at == 330:
            accepted = receiver.offer(now, uuid5(NAMESPACE_URL, "trip/receiver/330").hex, band="test",
                                      calibrated=False, power=-10, floor=-20, occupancy=0.2, overflow=True)
            if not accepted:
                raise ValueError("invalid receiver fixture")
            diagnostic, = receiver.poll(now)
            deliver(diagnostic)
        source = None
        if concerns and at in (320, 530):
            source = f"mark-{at}"
            trip.report(source, at, "mark")
        if concerns and at in (540, 550):
            source = "phone-warning"
            trip.report(source, at, "travel")
        checkpoint(journal, trip, source)
        if at == 340:
            journal.close()
            spool.db.close()
            spool = Spool(str(root / "edge.db"))
            journal = open_journal(root / "reports.db")
            trip = restore(journal)
            gps = PortableGPS(trip, zone=zone)

    receiver.stop()
    for _seq, payload in list(spool.pending()):
        result = core.ingest(payload, now, source_node="pico")
        if result != "accepted" or core.ingest(payload, now, source_node="pico") != "duplicate":
            raise RuntimeError("unexpected redelivery result")
        spool.confirm([(json.loads(payload)["event_id"], result)])
    # Simulate two deliveries to the private review store after reconnect.
    with sqlite3.connect(":memory:") as archive:
        archive.execute("CREATE TABLE reports(source TEXT PRIMARY KEY, body TEXT NOT NULL)")
        for _ in range(2):
            archive.executemany("INSERT OR IGNORE INTO reports VALUES (?,?)", journal.execute("SELECT * FROM reports"))
        received = {k: json.loads(v) for k, v in archive.execute("SELECT * FROM reports")}
    archive.close()
    journal.close()
    if received != trip.reports:
        raise RuntimeError("incomplete private replay")
    trip.reports = received
    events = core.events(synthetic=True)
    if capture is not None:
        capture.extend(events)
    diagnostics = [{"at": seconds_since(parse_ts(e["timestamp"]), START), "reason": "overflow"}
                   for e in events if "overflow" in e["quality"]["flags"]]
    summary = {"start_utc": format_ts(START), "diagnostics": diagnostics,
               "transport": [(0, "Offline"), (340, "Restart with pending events"), (at, "Reconnected")],
               "provenance": {"synthetic": True}, "review": trip.review(), "backlog": spool.backlog(),
               "home": [e["timestamp"] for e in events if e["event_type"] == "contact.state"],
               "equipment_episodes": enrolled_episodes(events).get((True, "pico", "kit"), 0),
               "overflows": len(diagnostics),
               "evidence": {k: {"camera": "missing", "audio": "disabled"} for k, r in trip.reports.items()
                            if r["kind"] == "mark"}}
    spool.db.close()
    core.close()
    return summary


def demo(*, capture=None):
    results = {}
    for name in ("journey", "control"):
        with TemporaryDirectory() as root:
            results[name] = run(Path(root), name == "journey", capture=capture if name == "journey" else None)
    return results

# Import only the minimized synthetic projection emitted by the demonstration.
# Never import the reports journal or connect to the operational database.
FIELDS = {
    "gps.fix": {"fix", "moving"},
    "sensor.health": {"state"},
    "presence.enrolled_device": {"enrollment_ref", "present", "withdrawn"},
    "contact.state": {"name", "open"},
}
MAX_BYTES = 4 * 1024 * 1024
MAX_ROWS = 4096
MAX_LINE = 16384


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def replay(stream, *, now, dry_run=False):
    """Bound the entire batch before replay. Return counts only. No live notifications."""
    data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES or data.count(b"\n") + int(not data.endswith(b"\n")) > MAX_ROWS:
        raise ValueError("batch limit exceeded")
    counts = dict(accepted=0, duplicate=0, expired=0, rejected=0)
    batch = {}
    for line in data.removesuffix(b"\n").split(b"\n") if data else ():
        try:
            if len(line) > MAX_LINE:
                raise ValueError("oversize")
            event = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
            if not isinstance(event, dict) or validate_event(event) or violation(event):
                raise ValueError("invalid")
            fields = FIELDS.get(event["event_type"])
            if not fields or not event["metadata"].keys() <= fields or event["provenance"]["synthetic"] is not True:
                raise ValueError("outside projection")
            at = parse_ts(event["timestamp"])
            if at > now:
                raise ValueError("future")
            if seconds_since(now, at) >= 72 * 3600:
                counts["expired"] += 1
                continue
            key = event["event_id"]
            if key in batch:
                counts["duplicate" if batch[key] == event else "rejected"] += 1
                continue
            batch[key] = event
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            counts["rejected"] += 1

    if dry_run:
        counts["accepted"] = len(batch)
        return counts
    core = CoreService()
    try:
        for event in sorted(batch.values(), key=lambda e: parse_ts(e["timestamp"])):
            outcome = core.ingest(json.dumps(event), now, source_node=event["node_id"])
            counts[outcome] += 1
        counts["equipment_episodes"] = sum(enrolled_episodes(core.events(synthetic=True)).values())
    finally:
        core.close()
    return counts
