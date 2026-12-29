import json
import socket
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_adapter_gps import GpsdGps, SimGps
from signalweave_events import validate_event

NOW = datetime(2026, 1, 5, 12, 0, 0, tzinfo=timezone.utc)
TPV = {"class": "TPV", "mode": 3, "time": "2026-01-05T11:59:59.000Z", "ept": 0.005, "lat": 40.0, "lon": -75.0}


class FakeGpsd:
    def __init__(self):
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.conn = None

    def adapter(self, **config):
        a = GpsdGps("gps", "node", {"port": self.port, **config})
        return a

    def accept(self):
        self.conn, _ = self.server.accept()
        self.conn.settimeout(2)
        return self.conn.recv(200)

    def send(self, *msgs):
        self.conn.sendall(b"".join(m if isinstance(m, bytes) else json.dumps(m).encode() + b"\n" for m in msgs))

    def close(self):
        if self.conn:
            self.conn.close()
        self.server.close()


@pytest.fixture
def gpsd():
    g = FakeGpsd()
    yield g
    g.close()


def connect(gpsd, adapter):
    assert adapter.poll(NOW) == []  # connected, nothing received yet
    assert gpsd.accept().startswith(b'?WATCH={"enable":true,"json":true,"pps":true}')


def poll_until_event(adapter, now):
    for _ in range(200):
        if events := adapter.poll(now):
            return events
        socket.socket().close()  # yield to the loopback stack
    raise AssertionError("no event")


def test_fix_with_pps_becomes_a_valid_event(gpsd):
    a = gpsd.adapter()
    connect(gpsd, a)
    pps = {"class": "PPS", "real_sec": 100, "real_nsec": 0, "clock_sec": 100, "clock_nsec": 2_000_000}
    gpsd.send({"class": "VERSION"}, b"garbage\n", {"class": "SKY", "uSat": 9}, pps, TPV)
    [e] = poll_until_event(a, NOW + timedelta(seconds=1))
    assert validate_event(e.to_dict()) == []
    assert e.timestamp == "2026-01-05T11:59:59Z" and e.timestamp_uncertainty_ms == 5.0
    assert e.metadata == {"fix": "3d", "pps": True, "lat": 40.0, "lon": -75.0, "satellites": 9,
                          "clock_offset_ms": 2.0}
    assert e.provenance["synthetic"] is False and e.privacy_class == "sensitive"
    a.stop()


def test_no_fix_does_not_trust_receiver_time_or_position(gpsd):
    a = gpsd.adapter()
    connect(gpsd, a)
    gpsd.send({**TPV, "mode": 1, "time": "1999-01-01T00:00:00Z"})
    [e] = poll_until_event(a, NOW)
    assert e.timestamp == "2026-01-05T12:00:00Z" and "lat" not in e.metadata
    assert e.quality["flags"] == ["no_fix"] and e.confidence == 0.0
    a.stop()


def test_position_false_sends_the_fix_without_the_place(gpsd):
    a = gpsd.adapter(position=False)
    connect(gpsd, a)
    gpsd.send({"class": "SKY", "uSat": 9}, TPV)
    [e] = poll_until_event(a, NOW)
    assert e.metadata == {"fix": "3d", "pps": False, "satellites": 9} and e.timestamp == "2026-01-05T11:59:59Z"
    assert validate_event(e.to_dict()) == []
    a.stop()
    with pytest.raises(ValueError, match="true or false"):  # "False" or "no" would be text, and count as yes
        gpsd.adapter(position="False")


def test_position_false_holds_for_the_simulated_gps_too():
    place = {"lat": 12.5, "lon": 45.25}
    [e] = SimGps("gps", "node", {**place, "position": False}).poll(NOW)
    assert not {"lat", "lon"} & set(e.metadata) and validate_event(e.to_dict()) == []
    [e] = SimGps("gps", "node", place).poll(NOW)
    assert round(e.metadata["lat"], 2) == 12.5
    with pytest.raises(ValueError, match="true or false"):
        SimGps("gps", "node", {"position": "False"})


def test_emits_at_most_once_per_period(gpsd):
    a = gpsd.adapter(period_s=60)
    connect(gpsd, a)
    gpsd.send(TPV)
    poll_until_event(a, NOW)
    gpsd.send(TPV)
    assert a.poll(NOW + timedelta(seconds=5)) == []
    a.stop()


def test_silent_gpsd_is_reported_as_a_failure(gpsd):
    a = gpsd.adapter(stale_after_s=10)
    connect(gpsd, a)
    with pytest.raises(TimeoutError):
        a.poll(NOW + timedelta(seconds=11))


def test_dropped_connection_raises_then_reconnects(gpsd):
    a = gpsd.adapter()
    connect(gpsd, a)
    gpsd.conn.close()
    with pytest.raises(ConnectionError):
        for _ in range(200):
            a.poll(NOW)
    connect(gpsd, a)
    a.stop()


def test_unreachable_gpsd_raises_for_the_supervisor():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(OSError):
        GpsdGps("gps", "node", {"port": port}).poll(NOW)


def test_a_gpsd_that_does_not_answer_does_not_hold_up_poll(monkeypatch):
    import time

    def silent(*a, **kw):  # a firewall that drops the SYN: the connect lasts until its timeout
        time.sleep(0.6)
        raise TimeoutError("timed out")

    monkeypatch.setattr(socket, "create_connection", silent)
    a = GpsdGps("gps", "node", {})
    for second in range(3):
        began = time.monotonic()
        try:
            a.poll(NOW + timedelta(seconds=second))
        except OSError:
            pass
        assert time.monotonic() - began < 0.3
    a.stop()


def test_an_unreachable_gpsd_is_tried_once_per_retry_period(monkeypatch):
    import time
    tries = []

    def refused(*a, **kw):
        tries.append(1)
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(socket, "create_connection", refused)
    a = GpsdGps("gps", "node", {"retry_s": 5})
    failures = 0
    for second in range(12):
        try:
            a.poll(NOW + timedelta(seconds=second))
        except OSError:
            failures += 1
        if a._attempt:
            a._attempt["thread"].join(2)
    assert len(tries) == 3 and failures >= 1  # at 0, 5 and 10 s, not every second
    time.sleep(0)


def test_portable_observer_on_existing_connection(gpsd):
    from signalweave_analytics.journey import Journey
    from signalweave_events import format_ts

    trip = Journey()
    with pytest.raises(ValueError):
        gpsd.adapter().bind_journey(trip)
    adapter = gpsd.adapter(position=False, period_s=0)
    elapsed = 0
    adapter.bind_journey(trip, clock=lambda: elapsed)
    connect(gpsd, adapter)
    for elapsed in (0, 10, 20, 30):
        now = NOW + timedelta(seconds=elapsed)
        gpsd.send(dict(TPV, time=format_ts(now), lon=elapsed * 0.0001, speed=8, eph=3, provenance={"synthetic": True}))
        for _ in range(200):
            events = adapter.poll(now)
            if trip.last == elapsed:
                break
            socket.socket().close()
        assert trip.last == elapsed
        assert events[0].metadata == {"fix": "3d", "pps": False}
        assert "lat" not in adapter._tpv and "lon" not in adapter._tpv
    assert trip.mode == "vehicular"
    elapsed = 46
    with pytest.raises(TimeoutError):
        adapter.poll(NOW + timedelta(seconds=elapsed))
    assert trip.started and not trip.covered
    adapter.stop()


def test_portable_automatically_recovers_lower_uptime(gpsd):
    from signalweave_analytics.journey import Journey

    trip = Journey()
    trip.control(1000, "start")
    adapter = gpsd.adapter(position=False)
    gps = adapter.bind_journey(trip, clock=lambda: 3)
    assert gps.elapsed(4) == 1001 and trip.started and trip.segment == 1
    adapter.stop()
