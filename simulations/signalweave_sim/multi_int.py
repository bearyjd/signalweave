"""Deterministic synthetic multi-source (Multi-INT) fusion scenario.

Fixed UTC timestamps, deterministic ids and scripted synthetic adapters carry accepted host
events through the real ``EdgeNode -> PrivacyFilter -> Spool -> CoreService`` path. The same
scenario runs in the lab profile (synthetic wireless identifiers kept) and the production
profile (identifiers dropped before spooling). No hardware, plugin checkout or network is used.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from signalweave_core import CoreService
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool
from signalweave_events import Event, make_event, parse_ts
from signalweave_sdk import Capabilities, SensorAdapter
from signalweave_sdk.simulated import DeterministicIds

START = datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc)
END = START + timedelta(minutes=80)
TICK_S = 60
SEED = 20261230

# Test-range / locally-administered values only: none can name a real subscriber or device.
SELECTOR_KINDS = {
    "wifi_mac": "02:aa:bb:cc:dd:01",
    "bt_mac": "02:11:22:33:44:55",
    "ble_mac": "c2:22:33:44:55:66",
    "imsi": "001010000000001",
    "imei": "000000000000001",
    "suci": "suci-0-001-01-0000-0-0-000000000001",
    "guti": "guti-001-01-0a0b0c-01020304",
    "tmsi": "0a0b0c010203",
    "tpms_id": "0a1b2c3d",
}
RAW_IDENTIFIER_VALUES = tuple(dict.fromkeys(SELECTOR_KINDS.values()))
IDENTIFIER_EVENT_COUNT = 15  # six selectors repeat twice; bt_mac, ble_mac and imei once
SELECTOR_KEY = {"wifi_mac": "mac", "bt_mac": "mac", "ble_mac": "mac",
                "imsi": "imsi", "imei": "imei", "suci": "suci", "guti": "guti", "tmsi": "tmsi",
                "tpms_id": "tpms_id"}
HOME = (40.0, -75.0)
STOP_A = (40.02, -74.98)
STOP_B = (40.04, -74.95)


def _at(minutes: int, seconds: int = 0) -> datetime:
    return START + timedelta(minutes=minutes, seconds=seconds)


def _gps_time() -> list[datetime]:
    out, t = [], START
    while t < END:
        out.append(t)
        t += timedelta(seconds=60)
    return out


def _move(frac: float) -> tuple[float, float]:
    lat = HOME[0] + (STOP_A[0] - HOME[0]) * frac
    lon = HOME[1] + (STOP_A[1] - HOME[1]) * frac
    return round(lat, 6), round(lon, 6)


@dataclass
class _Script:
    sensor_id: str
    node_id: str
    adapter_name: str
    adapter_version: str = "1.0.0"
    ids: DeterministicIds = field(init=False)
    events: list[Event] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.ids = DeterministicIds(SEED, self.sensor_id)

    def add(self, event_type: str, when: datetime, metadata: dict[str, Any], *, zone: str | None = None,
            privacy_class: str = "operational", stage: str = "normalized",
            retention_category: str = "standard", confidence: float = 1.0,
            timestamp_uncertainty_ms: float = 50.0, quality_flags: list[str] | None = None) -> Event:
        event = make_event(
            sensor_id=self.sensor_id, node_id=self.node_id, event_type=event_type, when=when,
            adapter=self.adapter_name, adapter_version=self.adapter_version, synthetic=True, zone=zone,
            confidence=confidence, quality_flags=quality_flags,
            timestamp_uncertainty_ms=timestamp_uncertainty_ms, stage=stage,
            retention_category=retention_category, privacy_class=privacy_class,
            metadata=metadata, id_factory=lambda: self.ids(when),
        )
        self.events.append(event)
        return event


class ScriptedAdapter(SensorAdapter):
    """Emit a fixed list of synthetic events when their timestamps come due."""

    synthetic = True

    def __init__(self, sensor_id: str, node_id: str, events: list[Event], *, adapter_name: str,
                 adapter_version: str = "1.0.0"):
        super().__init__(sensor_id, node_id, {})
        self.adapter_name, self.adapter_version = adapter_name, adapter_version
        self._events = sorted(events, key=lambda e: (parse_ts(e.timestamp), e.event_id))
        self._next = 0

    def capabilities(self) -> Capabilities:
        types = tuple(sorted({e.event_type for e in self._events}))
        return Capabilities(types, timestamp_precision_ms=50.0)

    def poll(self, now: datetime) -> list[Event]:
        due = []
        while self._next < len(self._events) and parse_ts(self._events[self._next].timestamp) <= now:
            due.append(self._events[self._next])
            self._next += 1
        self.health.events_emitted += len(due)
        return due


def _build_sensors() -> list[ScriptedAdapter]:
    sensors: dict[str, _Script] = {}

    def sensor(sensor_id: str, node_id: str, adapter: str, version: str = "1.0.0") -> _Script:
        sensors[sensor_id] = _Script(sensor_id, node_id, adapter, version)
        return sensors[sensor_id]

    # --- home site: fixed GPS, vision, gate/enrollment, RF and weather-like context --------
    home_gps = sensor("home-01-gps", "home-01", "sim-gps")
    for when in _gps_time():
        home_gps.add("gps.fix", when, {"fix": "3d", "lat": HOME[0], "lon": HOME[1], "satellites": 9,
                                       "moving": False, "pps": True}, timestamp_uncertainty_ms=20.0)

    home_cam = sensor("home-01-cam", "home-01", "sim-vision")
    for when, kind, direction in ((_at(5), "vision.vehicle.entered", "inbound"),
                                  (_at(25), "vision.vehicle.exited", "outbound")):
        home_cam.add(kind, when, {"track_id": "v1", "category": "car", "color": "silver",
                                  "direction": direction}, zone="driveway", privacy_class="sensitive",
                     stage="derived", confidence=0.91, timestamp_uncertainty_ms=200.0)

    vehicle_feed = sensor("home-01-wheel", "home-01", "sim-wheel")
    home_cam.add("vision.vehicle.entered", _at(50),
                 {"track_id": "v2", "category": "car", "color": "silver", "direction": "inbound"},
                 zone="driveway", privacy_class="sensitive", stage="derived")
    for minute in (5, 50):
        vehicle_feed.add("wireless.identifier_observed", _at(minute),
                         {"kind": "tpms_id", "tpms_id": SELECTOR_KINDS["tpms_id"]}, zone="driveway",
                         privacy_class="identifier", stage="raw", retention_category="ephemeral")

    home_gate = sensor("home-01-gate", "home-01", "sim-gate")
    for when, opened in ((_at(0), True), (_at(2), False), (_at(49), True), (_at(51), False)):
        home_gate.add("contact.state", when, {"name": "gate", "open": opened},
                      timestamp_uncertainty_ms=1000.0)
    for when, present in ((_at(0), True), (_at(12), False), (_at(50), True), (_at(70), False)):
        home_gate.add("presence.enrolled_device", when,
                      {"enrollment_ref": "phone", "present": present}, privacy_class="sensitive",
                      retention_category="short", timestamp_uncertainty_ms=60000.0)
    home_gate.add("presence.enrolled_device", _at(5),
                  {"enrollment_ref": "keyfob", "present": True}, privacy_class="sensitive",
                  retention_category="short", timestamp_uncertainty_ms=60000.0)
    home_gate.add("presence.enrolled_device", _at(20),
                  {"enrollment_ref": "keyfob", "present": False, "withdrawn": True},
                  privacy_class="sensitive", retention_category="short", timestamp_uncertainty_ms=60000.0)
    home_gate.add("presence.unrecognized", _at(30), {"present": True, "count": 2},
                  privacy_class="sensitive", timestamp_uncertainty_ms=60000.0)

    home_rf = sensor("home-01-rf", "home-01", "sim-sdr")
    for minute in (0, 15, 30, 45, 60, 75):
        home_rf.add("rf.band_power", _at(minute),
                    {"band": "ism_2g4", "center_hz": 2_437_000_000.0, "bandwidth_hz": 20_000_000.0,
                     "noise_floor_dbm": -93.5, "power_dbm": -71.2, "occupancy": 0.18},
                    privacy_class="public", stage="aggregate", timestamp_uncertainty_ms=1000.0)
    home_rf.add("rf.sweep", _at(30),
                {"band": "ism_2g4", "center_hz": 2_437_000_000.0, "power_dbm": -70.5,
                 "occupancy": 0.2, "band_count": 4},
                privacy_class="public", stage="aggregate", timestamp_uncertainty_ms=1000.0)

    # --- mobile node: distinct GPS coordinates, a no_fix gap and missing-location events ----
    mobile_gps = sensor("mobile-01-gps", "mobile-01", "sim-gps")
    gap_start, gap_end = _at(19), _at(42)
    for when in _gps_time():
        if gap_start <= when < gap_end:
            if int((when - gap_start).total_seconds() // 60) % 3 == 0:
                mobile_gps.add("gps.fix", when, {"fix": "none"}, quality_flags=["no_fix"],
                               timestamp_uncertainty_ms=20.0)
        elif when < gap_start:
            frac = min(1.0, max(0.0, (when - START).total_seconds() / (_at(18) - START).total_seconds()))
            lat, lon = _move(frac)
            mobile_gps.add("gps.fix", when, {"fix": "3d", "lat": lat, "lon": lon, "satellites": 8,
                                             "moving": frac < 1.0, "pps": True},
                           timestamp_uncertainty_ms=20.0)
        else:
            mobile_gps.add("gps.fix", when, {"fix": "3d", "lat": STOP_B[0], "lon": STOP_B[1],
                                             "satellites": 8, "moving": False, "pps": True},
                           timestamp_uncertainty_ms=20.0)

    mobile_cam = sensor("mobile-01-cam", "mobile-01", "sim-vision")
    for when, zone, track, direction, conf in (
            (_at(1), "street", "t1", "left", 0.82),
            (_at(14), "corner", "t2", "inbound", 0.78),
            (_at(30), "bus_stop", "t3", "right", 0.75),
            (_at(44), "plaza", "t4", "stationary", 0.88),
            (_at(45), "plaza", "t5", "stationary", 0.86)):
        mobile_cam.add("vision.person.detected", when,
                       {"track_id": track, "upper_color": "blue", "lower_color": "black",
                        "direction": direction}, zone=zone, privacy_class="sensitive",
                       stage="derived", confidence=conf, timestamp_uncertainty_ms=200.0)
    for _copy in range(2):  # one report copied with another event id must not corroborate itself
        mobile_cam.add("vision.person.detected", _at(8),
                       {"track_id": "t0", "upper_color": "yellow", "lower_color": "red",
                        "direction": "left"}, zone="street", privacy_class="sensitive",
                       stage="derived", confidence=0.65, timestamp_uncertainty_ms=200.0)

    selectors = sensor("mobile-01-selectors", "mobile-01", "plugin-mobile-bt-tpms", "0.1.0")
    selector_plan = (
        (_at(1), "wifi_mac", "street", -71),
        (_at(3), "bt_mac", "street", -66),
        (_at(4), "ble_mac", "street", -74),
        (_at(1), "imsi", "street", -80),
        (_at(6), "imei", "street", -82),
        (_at(14), "imsi", "corner", -88),
        (_at(14), "wifi_mac", "corner", -69),
        (_at(16), "suci", "street", -79),
        (_at(16), "guti", "street", -84),
        (_at(16), "tmsi", "street", -86),
        (_at(47), "suci", "plaza", -78),
        (_at(47), "guti", "plaza", -83),
        (_at(47), "tmsi", "plaza", -85),
    )
    for when, kind, zone, rssi in selector_plan:
        metadata: dict[str, Any] = {"kind": kind, SELECTOR_KEY[kind]: SELECTOR_KINDS[kind],
                                    "rssi_dbm": rssi}
        selectors.add("wireless.identifier_observed", when, metadata, zone=zone,
                      privacy_class="identifier", stage="raw", retention_category="ephemeral")

    # --- terrace: no GPS adapter, so its recurring appearance has no locations ------------
    terrace_cam = sensor("terrace-01-cam", "terrace-01", "sim-vision")
    for when, track, direction, conf in ((_at(50), "k1", "left", 0.70), (_at(65), "k2", "right", 0.74)):
        terrace_cam.add("vision.person.detected", when,
                        {"track_id": track, "upper_color": "green", "lower_color": "white",
                         "direction": direction}, zone="terrace", privacy_class="sensitive",
                        stage="derived", confidence=conf, timestamp_uncertainty_ms=200.0)
    terrace_wx = sensor("terrace-01-wx", "terrace-01", "sim-weather")
    for when, temp, raining, humidity in ((_at(0), 4.2, True, 82), (_at(40), 4.8, False, 79),
                                          (_at(70), 5.5, False, 76)):
        terrace_wx.add("weather.observation", when,
                       {"temp_c": temp, "raining": raining, "humidity_pct": humidity},
                       privacy_class="public", timestamp_uncertainty_ms=1000.0)

    return [ScriptedAdapter(s.sensor_id, s.node_id, s.events, adapter_name=s.adapter_name,
                            adapter_version=s.adapter_version) for s in sensors.values()]


class RecordingSpool(Spool):
    """A Spool that remembers every event it was asked to enqueue (after the privacy filter)."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.enqueued: list[dict[str, Any]] = []

    def enqueue(self, e: Event, *, again: bool = False) -> None:
        self.enqueued.append(e.to_dict())
        super().enqueue(e, again=again)


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


@dataclass
class MultiIntRun:
    profile: str
    core: CoreService
    nodes: dict[str, EdgeNode]
    transport: MemoryTransport
    events: list[dict[str, Any]]
    enqueued: list[dict[str, Any]]
    transport_payloads: list[str]
    logs: list[str]
    privacy_dropped: dict[str, int]
    ingest_outcomes: list[str]
    end: datetime


def run_multi_int(profile: str = "lab") -> MultiIntRun:
    """Run the deterministic scenario through edge nodes into a throwaway core."""
    if profile not in ("lab", "production"):
        raise ValueError(f"unknown profile {profile!r}")
    core = CoreService(":memory:", profile=profile)
    core.throwaway_data()
    transport = MemoryTransport()
    now = [START]
    outcomes: list[str] = []

    def deliver(topic: str, payload: bytes) -> None:
        outcomes.append(core.ingest(payload, now[0]))

    transport.subscribers.append(deliver)

    by_node: dict[str, list[ScriptedAdapter]] = defaultdict(list)
    for adapter in _build_sensors():
        by_node[adapter.node_id].append(adapter)
    nodes: dict[str, EdgeNode] = {}
    for node_id in sorted(by_node):
        spool = RecordingSpool()
        nodes[node_id] = EdgeNode(
            node_id, by_node[node_id], PrivacyFilter(PrivacyPolicy(profile, frozenset()), node_id),
            spool, transport, heartbeat_s=600,
        )

    capture = _LogCapture()
    logger = logging.getLogger("signalweave")
    old_level = logger.level
    logger.addHandler(capture)
    logger.setLevel(logging.DEBUG)
    try:
        for node in nodes.values():
            node.start()
        t = START
        while t < END:
            now[0] = t
            for node in nodes.values():
                node.tick(t)
            t += timedelta(seconds=TICK_S)
        now[0] = END
        for node in nodes.values():
            node.flush()
    finally:
        logger.removeHandler(capture)
        logger.setLevel(old_level)

    dropped: dict[str, int] = {}
    enqueued: list[dict[str, Any]] = []
    for node in nodes.values():
        for reason, count in node.privacy.dropped.items():
            dropped[reason] = dropped.get(reason, 0) + count
        enqueued.extend(node.spool.enqueued)  # type: ignore[attr-defined]

    return MultiIntRun(
        profile=profile,
        core=core,
        nodes=nodes,
        transport=transport,
        events=core.events(),
        enqueued=enqueued,
        transport_payloads=[payload.decode() for _topic, payload in transport.log],
        logs=capture.messages,
        privacy_dropped=dropped,
        ingest_outcomes=outcomes,
        end=END,
    )


def review_start(now: datetime) -> datetime:
    """Put the newest visit on one UTC day, inside ephemeral retention."""
    start = now - timedelta(hours=2)
    return start.replace(hour=min(start.hour, 22), minute=0, second=0, microsecond=0)


def seed_review(core: CoreService, day: datetime = START) -> None:
    """Replay three synthetic days with distinct IDs into a throwaway demo store."""
    import json

    from signalweave_events import format_ts, parse_ts

    run = run_multi_int(core.profile)
    try:
        for offset in (3, 1, 0):
            for event in run.events:
                if event["event_type"] not in {"gps.fix", "vision.person.detected", "vision.vehicle.entered",
                                                "vision.vehicle.exited", "wireless.identifier_observed"}:
                    continue
                if offset and event["event_type"] == "wireless.identifier_observed":
                    continue
                if offset == 3 and event["node_id"] == "terrace-01":
                    continue
                at = day + (parse_ts(event["timestamp"]) - START) - timedelta(days=offset)
                row = dict(event, timestamp=format_ts(at), event_id=f"d{offset}-{event['event_id']}")
                if core.ingest(json.dumps(row), at) != "accepted":
                    raise RuntimeError("Synthetic replay failed")
    finally:
        run.core.close()
        for node in run.nodes.values():
            node.spool._close()
