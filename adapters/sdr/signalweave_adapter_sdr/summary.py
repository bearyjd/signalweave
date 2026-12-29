"""Receive-only bridge for a cooperating capture process. Never opens hardware or a socket."""
from datetime import datetime
from queue import Empty, Full, Queue

from signalweave_events import Event, make_event, validate_event
from signalweave_events.privacy import EVENT_ID, LABEL, violation
from signalweave_sdk import Capabilities, SensorAdapter


class SummaryAdapter(SensorAdapter):
    """An existing receiver offers normalized summaries. Enqueue only validated, minimized events."""

    adapter_name = "sdr-summary"
    ready = False

    def __init__(self, sensor_id: str, node_id: str, *, synthetic: bool):
        super().__init__(sensor_id, node_id)
        if type(synthetic) is not bool:
            raise ValueError("expected a boolean source class")
        self.synthetic = synthetic
        self._queue: Queue[Event] = Queue(maxsize=64)
        self.dropped = 0

    def capabilities(self):
        return Capabilities(("rf.band_power", "sensor.health"), timestamp_precision_ms=1000.0,
                            notes="experimental summary input only")

    def offer(self, when: datetime, event_id: str, *, band: str, calibrated: bool,
              power: float, floor: float, occupancy: float, overflow: bool = False, suspect: bool = False) -> bool:
        """Power and floor are dBm only for a calibrated source. Never log rejected input."""
        if not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id):
            return False
        if not isinstance(band, str) or not LABEL.fullmatch(band):
            return False
        if not isinstance(when, datetime) or when.utcoffset() is None:
            return False
        if not all(type(v) is bool for v in (calibrated, overflow, suspect)):
            return False
        if not all(type(v) in (int, float) and -1000 <= v <= 1000 for v in (power, floor, occupancy)):
            return False
        if not 0 <= occupancy <= 1:
            return False
        flags = []
        if not calibrated:
            flags.append("uncalibrated")
        if overflow:
            flags.append("overflow")
        if suspect:
            flags.append("rate_suspect")
        kind = "sensor.health" if flags else "rf.band_power"
        metadata = ({"state": "degraded"} if flags else
                    {"band": band, "power_dbm": power, "noise_floor_dbm": floor, "occupancy": occupancy})
        event = make_event(node_id=self.node_id, sensor_id=self.sensor_id, when=when, event_id=event_id,
                           event_type=kind, stage="aggregate", metadata=metadata, adapter=self.adapter_name,
                           synthetic=self.synthetic, timestamp_uncertainty_ms=1000, quality_flags=flags,
                           quality_score=0 if flags else 1)
        data = event.to_dict()
        if validate_event(data) or violation(data):
            return False
        try:
            self._queue.put_nowait(event)
        except Full:
            self.dropped += 1
            return False
        return True

    def poll(self, now: datetime):
        events = []
        for _ in range(16):
            try:
                events.append(self._queue.get_nowait())
            except Empty:
                break
        self.ready = bool(events) and events[-1].event_type == "rf.band_power"
        # Prevent the supervisor from appending an OK heartbeat after a quality failure.
        self.fault_pending = bool(events) and not self.ready
        self.health.events_emitted += len(events)
        return events
