"""Frozen synthetic journey with local restart and a lost acknowledgement."""
import json
import sqlite3
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

from signalweave_analytics.journey import Journey, enrolled_episodes
from signalweave_core import CoreService
from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
from signalweave_edge.spool import Spool
from signalweave_events import make_event, validate_event

START = datetime(2026, 12, 29, 14, tzinfo=timezone.utc)


def run(root: Path, concerns=True):
    core = CoreService()
    spool = Spool(str(root / "edge.db"))
    trip = Journey()
    policies = {n: PrivacyFilter(PrivacyPolicy(), n) for n in ("home", "pico")}

    def emit(node, sensor, kind, meta, flags=None):
        event = make_event(node_id=node, sensor_id=sensor, when=now, event_type=kind, adapter="replay",
                           event_id=uuid5(NAMESPACE_URL, f"trip/{node}/{sensor}/{at}").hex,
                           metadata=meta, quality_flags=flags, synthetic=True, privacy_class="sensitive")
        if validate_event(event.to_dict()) or policies[node].apply([event], now) != [event]:
            raise ValueError("invalid fixture")
        if node == "home":
            if core.ingest(json.dumps(event.to_dict()), now, source_node=node) != "accepted":
                raise RuntimeError("home event rejected")
        else:
            spool.enqueue(event)

    # Private reports use a separate local journal. They never enter household history.
    journal = sqlite3.connect(root / "reports.db")
    journal.execute("CREATE TABLE reports(source TEXT PRIMARY KEY, body TEXT NOT NULL)")
    distance = 0
    for at in range(0, 1221, 10):
        now = START + timedelta(seconds=at)
        moving = any(a <= at < b for a, b in ((30, 100), (130, 220), (350, 430), (560, 620)))
        distance = distance + 80 if moving else 0
        gap = 140 <= at <= 170
        speed = 8 if moving else 0.2
        emit("pico", "gps", "gps.fix", {"fix": "none"} if gap else {"fix": "3d", "moving": moving},
             ["no_fix"] if gap else [])
        trip.fix(at, speed=speed, accuracy=50 if gap else 5, displacement=distance, home=at >= 620)
        if at in (50, 60, 120, 410):
            emit("pico", "equipment", "presence.enrolled_device", {"enrollment_ref": "kit", "present": at != 120})
        if at == 320:
            emit("home", "gate", "contact.state", {"name": "gate", "open": True})
        if at == 330:
            emit("pico", "receiver", "sensor.health", {"state": "degraded"}, ["overflow"])
        if concerns and at in (320, 530):
            trip.report(f"mark-{at}", at, "mark")
        if concerns and at in (540, 550):
            trip.report("phone-warning", at, "travel")
        if concerns and at in (320, 530, 540, 550):
            with journal:
                journal.executemany("INSERT OR IGNORE INTO reports VALUES (?,?)",
                                    [(k, json.dumps(v)) for k, v in trip.reports.items()])
        if at == 340:
            journal.close()
            journal = sqlite3.connect(root / "reports.db")
            checkpoint = root / "checkpoint.json"
            temp = checkpoint.with_suffix(".tmp")
            temp.write_text(json.dumps({**asdict(trip), "reports": {}}))
            temp.replace(checkpoint)
            spool.db.close()
            spool = Spool(str(root / "edge.db"))
            trip = Journey(**json.loads(checkpoint.read_text()))

            trip.reports = {k: json.loads(v) for k, v in journal.execute("SELECT * FROM reports")}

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
    summary = {"provenance": {"synthetic": True}, "review": trip.review(), "backlog": spool.backlog(),
               "home": [e["timestamp"] for e in events if e["event_type"] == "contact.state"],
               "equipment_episodes": enrolled_episodes(events).get((True, "pico", "kit"), 0),
               "overflows": sum("overflow" in e["quality"]["flags"] for e in events),
               "evidence": {k: {"camera": "missing", "audio": "disabled"} for k, r in trip.reports.items()
                            if r["kind"] == "mark"}}
    spool.db.close()
    core.close()
    return summary


def demo():
    results = {}
    for name in ("journey", "control"):
        with TemporaryDirectory() as root:
            results[name] = run(Path(root), name == "journey")
    return results
