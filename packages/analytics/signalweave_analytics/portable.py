"""Transient gpsd input for a single portable journey. Never serialize the receiver."""
from datetime import datetime
from math import asin, cos, hypot, isfinite, radians, sin, sqrt

from signalweave_events import parse_ts

from .journey import Journey


def _number(value, low, high):
    if type(value) not in (float, int) or not low <= value <= high:
        raise ValueError("invalid GPS field")
    return value


def _distance(a, b):
    lat, lon = a
    y, x = b
    h = sin((y - lat) / 2) ** 2 + cos(lat) * cos(y) * sin((x - lon) / 2) ** 2
    return 12_742_000 * asin(min(1, sqrt(h)))


class HomeZone:
    """Only a confirmed departure followed by a sustained, unambiguous stop can close a trip."""

    def __init__(self, lat, lon, radius_m):
        self._center = radians(_number(lat, -90, 90)), radians(_number(lon, -180, 180))
        self.radius = _number(radius_m, 30, 5000)
        self.departed = False
        self.reset_dwell()

    def reset_dwell(self):
        self._outside = self._inside = None

    def observe(self, point, error, speed, measured):
        distance = _distance(self._center, point)
        if distance - error > self.radius + 20:
            if self._outside is None:
                self._outside = measured
            if measured - self._outside >= 30:
                self.departed = True
        else:
            self._outside = None
        if self.departed and distance + error <= self.radius and speed < 0.5:
            if self._inside is None:
                self._inside = measured
            return measured - self._inside >= 600
        self._inside = None
        return False


class PortableGPS:
    """Elapsed seconds and UTC receipt times are independent. Keep only transient position anchors."""

    def __init__(self, trip: Journey, *, restart_at=None, zone=None):
        self.trip = trip
        self.zone = zone
        self._time = None
        self.not_before = None
        self._offset = 0
        if restart_at is not None and trip.received is not None:
            # A new monotonic epoch has no reliable duration relative to the old one.
            # Preserve ordering of old reports without guessing how long power was lost.
            boundary = max([trip.received] + [r["at"] for r in trip.reports.values()])
            self._offset = boundary - restart_at
            if trip.covered:
                trip.transitions.append((boundary, "gps_gap"))
            trip.covered = False
            trip.stopped = trip.last = None
            trip.control_at = trip.received = boundary
        self._clear()
        # A restored dwell cannot use the previous process's missing position anchor.
        trip.moving = trip.fast = None

    def elapsed(self, clock):
        """Convert a monotonic reading for Journey.control and Journey.report after a reboot."""
        return clock + self._offset

    def _clear(self):
        if self.zone is not None:
            self.zone.reset_dwell()
        self._anchor = self._previous = None
        self.quality = {"source": "gpsd", "valid": False}

    def tick(self, elapsed):
        """A silent or disconnected receiver must not imply continued coverage."""
        elapsed = self.elapsed(elapsed)
        trip = self.trip
        if trip.paused or trip.ended or not trip.covered:
            self._clear()
        elif isfinite(elapsed) and elapsed - trip.last > 15:
            self._gap(elapsed)

    def _gap(self, elapsed):
        self._clear()
        self.trip.fix(elapsed, speed=float("nan"), accuracy=float("nan"), displacement=float("nan"))

    def observe(self, msg: dict, now: datetime, elapsed: float, *, home=False):
        """Consume one gpsd TPV. A separate local geofence may assert confirmed home membership."""
        trip = self.trip
        if trip.paused or trip.ended:
            self._clear()
            return
        clock = elapsed
        elapsed = self.elapsed(clock)
        if not isfinite(elapsed) or (trip.received is not None and elapsed <= trip.received):
            return
        try:
            if msg.get("class") != "TPV" or msg.get("mode") not in (2, 3):
                raise ValueError
            stamp = msg["time"]
            if not isinstance(stamp, str) or not stamp.endswith("Z"):
                raise ValueError
            when = parse_ts(stamp)
            if self.not_before is not None and when < self.not_before:
                return
            age = _number((now - when).total_seconds(), 0, 15)
            speed = _number(msg["speed"], 0, 100)
            if "eph" in msg:
                error = msg["eph"]
            else:
                error = hypot(_number(msg["epx"], 0, 30), _number(msg["epy"], 0, 30))
            error = _number(error, 0, 30)
            point = radians(_number(msg["lat"], -90, 90)), radians(_number(msg["lon"], -180, 180))
            track = _number(msg["track"], 0, 360) if "track" in msg else None
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            self._gap(elapsed)
            return
        measured = elapsed - age
        if not trip.covered:
            self._clear()
            if trip.control_at is not None and measured < trip.control_at:
                return
        if (self._time is not None and when <= self._time) or (trip.last is not None and measured <= trip.last):
            self.tick(clock)
            return
        if not trip.covered and trip.transitions and measured < trip.transitions[-1][0]:
            return
        if trip.covered and measured - trip.last > 15:
            self._clear()
        if self._previous is not None:
            bound = 100 * (measured - trip.last) + self.quality["accuracy_m"] + error
            if _distance(self._previous, point) > bound:
                self._gap(elapsed)
                return
        if self._anchor is None or trip.moving is None:
            self._anchor = point
        if self.zone is not None:
            home = self.zone.observe(point, error, speed, measured)
        trip.fix(elapsed, speed=speed, accuracy=error, displacement=_distance(self._anchor, point), age=age, home=home)
        if trip.ended:
            self._clear()
            return
        self._previous, self._time = point, when
        self.quality = {"source": "gpsd", "valid": True, "accuracy_m": error, "speed_mps": speed,
                        "heading_deg": track, "age_s": age}
