"""GPS adapter reading from a running gpsd over its JSON protocol.

Tested against a fake server written from the gpsd_json documentation, and tried with a real gpsd and one USB receiver
on a Raspberry Pi 5. Accuracy and PPS were not measured. Protocol: https://gpsd.gitlab.io/gpsd/gpsd_json.html

The adapter reports time quality; it does not discipline the system clock (that is chrony's job).
`clock_offset_ms` is system clock minus GPS time, and is only present when gpsd reports PPS.
"""
from __future__ import annotations

import json
import socket
import threading
import time
from datetime import datetime

from signalweave_events import make_event, parse_ts
from signalweave_sdk import Capabilities, Reason, SensorAdapter, not_after, seconds_since

WATCH = b'?WATCH={"enable":true,"json":true,"pps":true};\n'
MAX_BUFFER = 256 * 1024


def sends_position(config: dict) -> bool:
    """The setting `position`. Anything but true or false is refused: a slip must not send what was to stay here."""
    wanted = config.get("position", True)
    if not isinstance(wanted, bool):
        raise ValueError("position takes true or false")
    return wanted


def tells_motion(config: dict) -> bool:
    """The setting `motion`: whether to tell that the receiver moves. Off unless asked for: it shows when you travel."""
    wanted = config.get("motion", False)
    if not isinstance(wanted, bool):
        raise ValueError("motion takes true or false")
    return wanted


class Motion:
    """Moving or standing, from the speed that a receiver with a fix reports. A change needs the new state to hold for
    a while, so that a red light is not the end of a journey and one stray speed is not the start of one. A short time
    without a speed changes nothing; after `lost_after_s` without one it no longer counts as moving, so that a car that
    lost its fix in a garage, or a GPS that failed, does not stay on the road for good. None until there is enough to
    say."""

    GAP_S = 30.0  # reports further apart than this do not add up to a state that held

    def __init__(self, config: dict):
        self.fast = float(config.get("moving_speed_mps", 2.5))  # about 9 km/h: more than walking, or than GPS noise
        self.slow = float(config.get("still_speed_mps", 1.0))
        self.moving_after_s = float(config.get("moving_after_s", 20))
        self.still_after_s = float(config.get("still_after_s", 180))
        self.lost_after_s = float(config.get("lost_after_s", 300))
        if (not 0 < self.slow <= self.fast or self.moving_after_s < 0 or self.still_after_s < 0
                or self.lost_after_s <= 0):
            raise ValueError("motion needs 0 < still_speed_mps <= moving_speed_mps and no negative times")
        self.moving: bool | None = None
        self._since: datetime | None = None  # since when the speed has spoken for the other state
        self._toward: bool | None = None
        self._heard: datetime | None = None  # the last speed

    def expire(self, now: datetime) -> None:
        # a clock that is corrected by a moment is no lost receiver (timing.seconds_since allows the same)
        if self.moving and self._heard and not -1 <= (now - self._heard).total_seconds() < self.lost_after_s:
            self.moving, self._toward = False, None

    def see(self, speed: object, now: datetime) -> bool:
        """True if the state changed with this report."""
        if isinstance(speed, bool) or not isinstance(speed, (int, float)):
            self._toward = None
            return False
        if self._heard and not 0 <= (now - self._heard).total_seconds() <= self.GAP_S:
            self._toward = None
        self._heard = now
        toward = True if speed >= self.fast else False if speed < self.slow else None
        if toward is None or toward == self.moving:
            self._toward = None
            return False
        if toward != self._toward:
            self._toward, self._since = toward, now
        if seconds_since(now, self._since) < (self.moving_after_s if toward else self.still_after_s):
            return False
        self.moving, self._toward = toward, None
        return True


class GpsdGps(SensorAdapter):
    """config: host, port, period_s (min seconds between events), stale_after_s, retry_s (wait after a failed
    connect), position (false: latitude and longitude are left out, and only fix, time quality and satellites are sent),
    motion (true: say whether the receiver moves, from its speed; needs no position; moving_speed_mps, still_speed_mps,
    moving_after_s, still_after_s, lost_after_s).
    Connecting happens in a worker thread, so that an unreachable gpsd never holds up `poll`."""

    adapter_name = "gpsd"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._portable = None
        self._sends_position = sends_position(self.config)
        self._motion = Motion(self.config) if tells_motion(self.config) else None
        self._sock: socket.socket | None = None
        self._attempt: dict | None = None  # {"thread", "sock", "error", "cancel"} of a connect in progress
        self._failed_at: datetime | None = None  # the last failed connect
        self._connect_error: Exception | None = None
        self._reset()

    def bind_journey(self, trip, *, clock=time.monotonic, reboot=False, zone=None):
        """Opt in locally before polling. Use the same monotonic clock for controls and marks."""
        if self._sends_position:
            raise ValueError("portable journeys require position=false")
        from signalweave_analytics.portable import PortableGPS

        reading = clock()
        reset = reboot or (trip.received is not None and reading < trip.received)
        self._portable = PortableGPS(trip, restart_at=reading if reset else None, zone=zone)
        self._clock = clock
        return self._portable

    def _reset(self) -> None:
        self._buf = b""
        self._tpv: dict | None = None
        self._pps: dict | None = None
        self._satellites: int | None = None
        self._last_tpv_at: datetime | None = None
        self._connected_at: datetime | None = None
        self._last_emit: datetime | None = None

    def capabilities(self) -> Capabilities:
        return Capabilities(("gps.fix",), timestamp_precision_ms=1000.0, requires_hardware=True)

    def stop(self) -> None:
        if self._attempt:  # a connect still running closes its own socket when it ends
            self._attempt["cancel"] = True
            self._attempt = None
        self._failed_at, self._connect_error = None, None
        self._close()
        self._portable = None
        if self._motion:  # switched off, it says nothing
            self._motion, self.moving = Motion(self.config), None
        super().stop()

    def _close(self) -> None:
        if self._sock:
            self._sock.close()
        self._sock = None
        self._reset()

    def _dial(self, attempt: dict, host: str, port: int) -> None:
        try:
            sock = socket.create_connection((host, port), timeout=2)
            try:
                sock.sendall(WATCH)
                sock.setblocking(False)
            except BaseException:
                sock.close()
                raise
            attempt["sock"] = sock
            if attempt["cancel"]:
                sock.close()
        except Exception as exc:  # noqa: BLE001 - raised by the next poll
            attempt["error"] = exc.with_traceback(None)

    def _connect(self, now: datetime) -> None:
        """Start (or collect) a connect without waiting for it; `self._sock` is set once it has succeeded."""
        att = self._attempt
        if att is None:
            if seconds_since(now, self._failed_at) < float(self.config.get("retry_s", 5)):
                raise self._connect_error or ConnectionError(Reason("gpsd is not reachable"))
            att = self._attempt = {"sock": None, "error": None, "cancel": False}
            att["thread"] = threading.Thread(
                target=self._dial, name=f"gpsd-{self.sensor_id}", daemon=True,
                args=(att, self.config.get("host", "127.0.0.1"), int(self.config.get("port", 2947))))
            att["thread"].start()
            att["thread"].join(0.05)  # a gpsd on this machine answers at once
        elif att["thread"].is_alive():
            return
        if att["thread"].is_alive():
            return
        self._attempt = None
        if att["error"] is not None:
            self._failed_at = now
            self._connect_error = att["error"]
            raise att["error"]
        self._sock, self._connected_at = att["sock"], now
        self._failed_at, self._connect_error = None, None

    def _drain(self, now: datetime) -> None:
        assert self._sock
        # Bounded so a chatty server cannot hold up the other adapters.
        for _ in range(64):
            try:
                chunk = self._sock.recv(4096)
            except BlockingIOError:
                break
            if not chunk:
                self._close()
                raise ConnectionError(Reason("gpsd closed the connection"))
            self._buf += chunk
            *lines, self._buf = self._buf.split(b"\n")
            for line in lines:
                self._handle(line, now)
            if len(self._buf) > MAX_BUFFER:
                self._close()
                raise ValueError(Reason("gpsd sent an oversized line"))

    def _handle(self, line: bytes, now: datetime) -> None:
        try:
            msg = json.loads(line)
            cls = msg.get("class")
        except (ValueError, AttributeError):
            return  # tolerate noise; staleness detection catches a stream that is all noise
        if cls == "TPV":
            self._tpv, self._last_tpv_at = msg, now
            if self._portable:
                self._portable.observe(msg, now, self._clock())
                self._tpv = {k: msg[k] for k in ("mode", "time", "ept") if k in msg}
            if self._motion:
                fix = msg.get("mode", 0) in (2, 3) and "time" in msg
                if self._motion.see(msg.get("speed") if fix else None, now):
                    self.moving = self._motion.moving
        elif cls == "SKY" and "uSat" in msg:
            self._satellites = msg["uSat"]
        elif cls == "PPS" and {"real_sec", "real_nsec", "clock_sec", "clock_nsec"} <= msg.keys():
            self._pps = msg

    def poll(self, now: datetime):
        try:
            return self._poll(now)
        finally:
            if self._portable:
                self._portable.tick(self._clock())

    def _poll(self, now):
        if self._motion:  # first: also when gpsd cannot be reached, a lost receiver must not count as moving for good
            self._motion.expire(now)
            self.moving = self._motion.moving
        if self._sock is None:
            self._connect(now)
            if self._sock is None:  # still connecting
                return []
        self._drain(now)
        stale_after = float(self.config.get("stale_after_s", 10))
        self._last_tpv_at = not_after(self._last_tpv_at, now)
        self._connected_at = not_after(self._connected_at, now)
        if seconds_since(now, self._last_tpv_at or self._connected_at) > stale_after:
            self._close()
            raise TimeoutError(Reason(f"no position report from gpsd for over {stale_after:g}s"))
        period = float(self.config.get("period_s", 60))
        if self._tpv is None or seconds_since(now, self._last_emit) < period:
            return []
        self._last_emit = now
        self.health.events_emitted += 1
        return [self._event(self._tpv, now)]

    def _event(self, tpv: dict, now: datetime):
        mode = tpv.get("mode", 0)
        locked = mode >= 2 and "time" in tpv  # without a fix the receiver's time may be random
        meta: dict = {"fix": {2: "2d", 3: "3d"}.get(mode, "none"), "pps": self._pps is not None}
        if locked and self._sends_position:
            meta.update({k: tpv[k] for k in ("lat", "lon") if k in tpv})
        if self.moving is not None:
            meta["moving"] = self.moving
        if self._satellites is not None:
            meta["satellites"] = self._satellites
        if self._pps:
            p = self._pps
            meta["clock_offset_ms"] = round((p["clock_sec"] - p["real_sec"]) * 1e3
                                            + (p["clock_nsec"] - p["real_nsec"]) / 1e6, 6)
            self._pps = None  # report a pulse once; pps=False if none arrived since
        ept = tpv.get("ept")
        return make_event(
            sensor_id=self.sensor_id, node_id=self.node_id, event_type="gps.fix",
            when=parse_ts(tpv["time"]) if locked else now,
            adapter=self.adapter_name, adapter_version=self.adapter_version,
            confidence=1.0 if locked else 0.0, quality_score=1.0 if locked else 0.2,
            quality_flags=[] if locked else ["no_fix"],
            timestamp_uncertainty_ms=ept * 1000.0 if locked and ept is not None else 1000.0,
            privacy_class="sensitive", metadata=meta)
