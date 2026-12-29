"""Explicit local GPS worker. Share a private journal with the owner UI, never the household store."""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from signalweave_adapter_gps import GpsdGps
from signalweave_analytics.journey import Journey
from signalweave_analytics.portable import HomeZone
from signalweave_events import parse_ts

from .journeys import Conflict, _current, _stamp, apply, transaction


def read_zone(path):
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise PermissionError
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or set(data) != {"lat", "lon", "radius_m"}:
        raise ValueError
    return HomeZone(**data)


def record(db, trip, when, continuing):
    """Only merge consecutive observations in the same segment. Never bridge a gap."""
    stamp = _stamp(when)
    latest = db.execute("SELECT since,until,segment,mode FROM coverage ORDER BY since DESC LIMIT 1").fetchone()
    if latest:
        since, until, segment, mode = latest
        if stamp <= until:
            return False
        same = continuing and segment == trip.segment and mode == trip.mode
        if same and when - parse_ts(until) <= timedelta(seconds=15):
            db.execute("UPDATE coverage SET until=? WHERE since=?", (stamp, since))
            return True
    db.execute("INSERT INTO coverage VALUES(?,?,?,?)", (stamp, stamp, trip.segment, trip.mode))
    return True


class Follower:
    def __init__(self, path, zone, adapter, clock=time.monotonic):
        self.path, self.zone, self.adapter, self.clock = path, zone, adapter, clock
        self.revision = object()
        self.trip = None

    def _stop(self):
        self.adapter.stop()
        self.trip = self.gps = None

    def step(self, now):
        with transaction(self.path, now) as db:
            revision, state = _current(db)
            armed, departed, segment, mode = db.execute("SELECT armed,departed,segment,mode FROM gps").fetchone()
            control = db.execute("SELECT at FROM journal WHERE id=?", (revision,)).fetchone()
        if state == "paused" or not armed:
            if self.trip is not None:
                self._stop()
            return
        if self.trip is None or self.revision != revision:
            if self.trip is not None:
                self.adapter.stop()
            self.revision = revision
            self.zone.departed = bool(departed)
            self.trip = Journey(started=state == "active", segment=max(1, segment) if state == "active" else 0)
            if mode in ("stopped", "parked"):
                self.trip.mode = mode
            self.gps = self.adapter.bind_journey(self.trip, clock=self.clock, zone=self.zone)
            if control:
                self.gps.not_before = parse_ts(control[0])
            self.adapter.start()
            self.continuing = False
        trip = self.trip
        previous = trip.last
        try:
            self.adapter.poll(now)
        except (OSError, ValueError, TypeError, OverflowError):
            # An unavailable receiver must not end a trip. The adapter retries connections.
            pass  # GpsdGps.poll advances expiry in its finally block.
        if not trip.covered or trip.transitions:
            self.continuing = False
        if not trip.started:
            trip.transitions[:] = trip.transitions[-1:]
            return
        with transaction(self.path, now) as db:
            if _current(db) != (revision, state):
                # The owner's pause or end won the race while GPS was polled.
                self._stop()
                return
            if state == "idle":
                self.revision = str(uuid.uuid4())
                apply(db, now, dict(action="start", id=self.revision, revision=revision))
            if trip.ended:
                apply(db, now, dict(action="end", id=str(uuid.uuid4()), revision=self.revision))
                db.execute("UPDATE gps SET armed=1")
                self._stop()
                return
            db.execute("UPDATE gps SET departed=?,segment=?", (self.zone.departed, trip.segment))
            if not trip.covered:
                db.execute("UPDATE gps SET last_fix=NULL")
            elif trip.last != previous:
                when = now - timedelta(seconds=self.gps.quality["age_s"])
                started, = db.execute("SELECT started FROM current").fetchone()
                if _stamp(when) >= started and record(db, trip, when, self.continuing):
                    db.execute("UPDATE gps SET last_fix=?,mode=?", (_stamp(when), trip.mode))
                    self.continuing = True
        # Keep the latest coverage boundary to reject delayed reports after a gap.
        if trip.covered:
            trip.transitions.clear()
        else:
            trip.transitions[:] = trip.transitions[-1:]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    parser.add_argument("--home", type=Path, required=True)
    args = parser.parse_args()
    import fcntl

    with args.journal.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        adapter = GpsdGps("owner-gps", "portable", {"position": False})
        worker = Follower(args.journal, read_zone(args.home), adapter)
        try:
            while True:
                worker.step(datetime.now(timezone.utc))
                time.sleep(1)
        finally:
            adapter.stop()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, sqlite3.Error, Conflict):
        raise SystemExit("GPS journal unavailable. Check private files, disk space and running worker.") from None
