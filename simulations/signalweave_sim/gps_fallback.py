"""Synthetic, synchronized 10-second GPS slots. No live input, pairing or location storage."""
import json
import sys
from datetime import timedelta
from math import radians
from pathlib import Path

from signalweave_analytics.journey import Journey
from signalweave_analytics.portable import PortableGPS, _distance
from signalweave_events import format_ts

from .journey import START

STEP = 10


def fix(at, **changes):
    return {"class": "TPV", "mode": 3, "time": format_ts(START + timedelta(seconds=at)),
            "lat": 0.0, "lon": 0.0, "eph": 4, "speed": 0, "provenance": {"synthetic": True}, **changes}


def candidate(receiver, message, now, at):
    # Delayed fixes cannot vote in a simultaneous comparison or extend a recovery streak.
    if message is None:
        return None
    if message.get("provenance", {}).get("synthetic") is not True:
        raise ValueError("synthetic fixes required")
    if message.get("time") != format_ts(now):
        return None
    receiver.observe(message, now, at)
    if receiver.trip.last != at or not receiver.trip.covered:
        return None
    point = radians(message["lat"]), radians(message["lon"])
    return point, receiver.quality["accuracy_m"]


class Rehearsal:
    """Keep candidate validation separate from the single writer of the owner's journey."""

    def __init__(self):
        self.trip = Journey()
        self.trip.control(0, "start")
        self.writer = PortableGPS(self.trip)
        self.at = 0
        self.reset()

    def reset(self):
        self.primary = PortableGPS(Journey())
        self.phone = PortableGPS(Journey())
        self.source = "gpsd"
        self.returning = 0
        self.last_primary = self.at

    def step(self, gpsd, phone=None, *, paired=False, enabled=False):
        self.at += STEP
        now = START + timedelta(seconds=self.at)
        allowed = paired is True and enabled is True
        if self.trip.paused or self.trip.ended:
            self.reset()
            self.writer.tick(self.at)
            return "inactive"
        if not allowed:
            self.phone = PortableGPS(Journey())
            self.returning = 0
            if self.source == "phone":
                self.source = "gpsd"
                return self.gap("revoked")

        a = candidate(self.primary, gpsd, now, self.at)
        b = candidate(self.phone, phone, now, self.at) if allowed else None
        if a:
            self.last_primary = self.at
        if a and b and _distance(a[0], b[0]) > a[1] + b[1]:
            self.returning = 0
            return self.gap("disagreement")

        if self.source == "phone":
            self.returning = self.returning + 1 if a else 0
            if self.returning >= 3:
                self.source = "gpsd"
                self.returning = 0
                return self.gap("handover")
        elif not a and b and self.at - self.last_primary > 15:
            self.source = "phone"

        selected = a if self.source == "gpsd" else b
        if not selected:
            return self.gap("unavailable")
        self.writer.observe(gpsd if self.source == "gpsd" else phone, now, self.at)
        return self.source if self.trip.covered and self.trip.last == self.at else "unavailable"

    def gap(self, reason):
        self.writer.observe(fix(self.at, mode=1), START + timedelta(seconds=self.at), self.at)
        return reason


def replay():
    run = Rehearsal()
    timeline = []
    for at in range(10, 111, STEP):
        primary = None if at in (20, 30, 50) else fix(at)
        if at == 60:
            primary = fix(at, lon=0.001)
        status = run.step(primary, fix(at), paired=True, enabled=True)
        timeline.append({"elapsed_s": at, "status": status})
        if at == 60:
            run.trip.report("gap-mark", at, "mark")
    return {"provenance": {"synthetic": True}, "hardware_tested": False, "timeline": timeline,
            "gap_mark_unlocated": run.trip.reports["gap-mark"]["segment"] is None,
            "review_reasons": run.trip.review()["reasons"]}


if __name__ == "__main__":
    with Path(sys.argv[1]).open("x", encoding="utf-8") as output:
        json.dump(replay(), output, indent=2, sort_keys=True)
        output.write("\n")
