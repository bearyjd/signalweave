"""`SpectrumAdapter.poll` must return promptly whatever the radio does. The radio is a fake SoapySDR."""
import sys
import threading
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

np = pytest.importorskip("numpy")

from signalweave_adapter_sdr import spectrum
from signalweave_adapter_sdr.spectrum import SpectrumAdapter

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)
PROMPT_S = 0.5  # far below the 2 s a stalled read takes, with room for a loaded machine
BANDS = [{"name": "ism", "center_hz": 915e6, "sample_rate": 2e6}]


def noise(n, seed=0):
    rng = np.random.default_rng(seed)
    return (0.01 * (rng.standard_normal(n) + 1j * rng.standard_normal(n))).astype(np.complex64)


class Radio:
    """Behaviour of the fake device, changed by the tests while it runs."""

    def __init__(self):
        self.mode = "ok"  # ok | stall | hang | slow | error
        self.repeat = 1
        self.open_error = False
        self.open_wait: threading.Event | None = None
        self.release = threading.Event()  # ends a hang
        self.reading = threading.Event()
        self.calls: list[str] = []
        self.devices = 0
        self.in_read = False
        self.closed_during_read = False
        radio = self

        class Device:
            def __init__(self, args):
                radio.devices += 1
                if radio.open_wait:
                    radio.open_wait.wait(10)
                if radio.open_error:
                    raise RuntimeError("no device")

            def setupStream(self, *a):
                return "stream"

            def setSampleRate(self, *a):
                radio.calls.append("setSampleRate")

            def setFrequency(self, *a):
                pass

            def activateStream(self, stream):
                radio.calls.append("activate")

            def deactivateStream(self, stream):
                radio.calls.append("deactivate")

            def closeStream(self, stream):
                radio.closed_during_read |= radio.in_read
                radio.calls.append("close")

            def readStream(self, stream, buffs, n, timeoutUs=0):
                radio.in_read = True
                radio.reading.set()
                try:
                    if radio.mode == "hang":  # ignores its timeout
                        radio.release.wait(10)
                    if radio.mode == "error":
                        return types.SimpleNamespace(ret=-2)
                    if radio.mode == "stall":
                        time.sleep(0.01)
                        return types.SimpleNamespace(ret=-1)
                    if radio.mode == "slow":
                        time.sleep(0.05)
                        n = 8192
                    buffs[0][:n] = np.repeat(noise(n // radio.repeat), radio.repeat)
                    return types.SimpleNamespace(ret=n)
                finally:
                    radio.in_read = False

        self.module = types.SimpleNamespace(Device=Device, SOAPY_SDR_RX="rx", SOAPY_SDR_CF32="CF32",
                                            SOAPY_SDR_OVERFLOW=-4, SOAPY_SDR_TIMEOUT=-1, SOAPY_SDR_WARNING=4,
                                            setLogLevel=lambda level: None, registerLogHandler=lambda handler: None)


@pytest.fixture
def radio(monkeypatch):
    radio = Radio()
    monkeypatch.setitem(sys.modules, "SoapySDR", radio.module)
    yield radio
    radio.release.set()


@pytest.fixture
def make():
    made = []

    def build(**config):
        adapter = SpectrumAdapter("sdr", "n", {"period_s": 60, "bands": BANDS, **config})
        made.append(adapter)
        return adapter

    yield build
    for adapter in made:
        worker = adapter._job.thread if adapter._job else None
        adapter.stop()
        if worker:
            worker.join(5)


def timed_poll(adapter, when=T0):
    began = time.monotonic()
    try:
        return adapter.poll(when)
    finally:
        assert time.monotonic() - began < PROMPT_S


def finish(adapter, when=T0, limit=10.0):
    """Poll, never slowly, until the measurement in hand is over: its events, or its error."""
    end = time.monotonic() + limit
    while time.monotonic() < end:
        events = timed_poll(adapter, when)
        if events:
            return events
        time.sleep(0.01)
    raise AssertionError("the measurement never ended")


def test_poll_starts_a_measurement_and_a_later_one_hands_it_out(radio, make):
    adapter = make()
    assert timed_poll(adapter) == []
    adapter._job.thread.join(5)
    events = timed_poll(adapter, T0 + timedelta(seconds=7))
    assert [e.event_type for e in events] == ["rf.band_power", "rf.spectrum"]
    assert {e.timestamp for e in events} == {"2026-01-05T00:00:00Z"}  # when it was measured
    assert adapter.health.events_emitted == 2
    assert timed_poll(adapter, T0 + timedelta(seconds=59)) == [] and adapter._job is None
    assert timed_poll(adapter, T0 + timedelta(seconds=60)) == [] and finish(adapter, T0 + timedelta(seconds=60))
    assert radio.devices == 1  # the source stays open


def test_a_slow_open_does_not_hold_poll(radio, make):
    radio.open_wait = threading.Event()
    adapter = make()
    for _ in range(3):
        assert timed_poll(adapter) == []
    radio.open_wait.set()
    assert finish(adapter) and radio.devices == 1


def test_a_slow_device_delays_the_events_and_not_poll(radio, make):
    radio.mode = "slow"
    adapter = make()
    polls = 0
    assert timed_poll(adapter) == []
    while not timed_poll(adapter):
        polls += 1
        time.sleep(0.01)
    assert polls > 5  # it really was slow


def test_a_stalled_device_fails_at_the_deadline_without_holding_poll(radio, make):
    radio.mode = "stall"
    adapter = make()
    with pytest.raises(TimeoutError, match="too few samples"):
        finish(adapter)
    assert radio.calls[-2:] == ["deactivate", "close"]
    radio.mode = "ok"  # plugged in again: tried at once, not a period later
    assert finish(adapter) and radio.devices == 2


def test_a_read_that_never_returns_is_reported_and_not_doubled(radio, make, monkeypatch):
    monkeypatch.setattr(spectrum, "STUCK_S", 0.05)
    monkeypatch.setattr(spectrum, "read_deadline", lambda n, rate: 0.05)
    radio.mode = "hang"
    adapter = make()
    assert timed_poll(adapter) == []
    assert radio.reading.wait(5)
    time.sleep(0.2)
    for _ in range(3):
        with pytest.raises(TimeoutError, match="stuck"):
            timed_poll(adapter)
    assert radio.devices == 1
    radio.mode = "ok"
    radio.release.set()
    adapter._job.thread.join(5)
    with pytest.raises(TimeoutError, match="too few samples"):  # its own deadline passed meanwhile
        timed_poll(adapter)
    monkeypatch.undo()
    monkeypatch.setitem(sys.modules, "SoapySDR", radio.module)
    assert finish(adapter) and radio.devices == 2


@pytest.mark.parametrize("fault", ["read", "open"])
def test_errors_come_out_of_a_later_poll(radio, make, fault):
    radio.mode = "error" if fault == "read" else "ok"
    radio.open_error = fault == "open"
    adapter = make()
    assert timed_poll(adapter) == []
    adapter._job.thread.join(5)
    with pytest.raises(OSError if fault == "read" else RuntimeError) as caught:
        timed_poll(adapter)
    frames, tb = [], caught.value.__traceback__
    while tb:
        frames.append(tb.tb_frame.f_code.co_name)
        tb = tb.tb_next
    assert "readStream" not in frames and "_measurement" not in frames  # no traceback holding samples
    radio.mode, radio.open_error = "ok", False
    assert finish(adapter)


@pytest.mark.parametrize("mode", ["stall", "slow"])
def test_stop_in_the_middle_of_a_read_abandons_it_and_closes(radio, make, mode):
    radio.mode = mode
    adapter = make(averages=4096)  # minutes at the slow rate
    timed_poll(adapter)
    assert radio.reading.wait(5)
    worker = adapter._job.thread
    began = time.monotonic()
    adapter.stop()
    assert time.monotonic() - began < PROMPT_S + 0.5 and not worker.is_alive()
    assert radio.calls[-2:] == ["deactivate", "close"] and radio.calls.count("close") == 1
    assert not radio.closed_during_read and adapter.health.state == "stopped"
    radio.mode = "ok"
    adapter.config["averages"] = 64
    assert finish(adapter) and radio.devices == 2  # started again: nothing of the old read is left


def test_stop_with_a_hung_read_leaves_the_stream_to_the_worker(radio, make, monkeypatch):
    monkeypatch.setattr(spectrum, "STOP_WAIT_S", 0.05)
    radio.mode = "hang"
    adapter = make()
    timed_poll(adapter)
    assert radio.reading.wait(5)
    worker = adapter._job.thread
    began = time.monotonic()
    adapter.stop()
    assert time.monotonic() - began < PROMPT_S and "close" not in radio.calls
    assert timed_poll(adapter) == [] and radio.devices == 1  # no second stream beside the hung one
    radio.mode = "ok"
    radio.release.set()
    worker.join(5)
    assert radio.calls.count("close") == 1 and not radio.closed_during_read
    assert finish(adapter) and radio.devices == 2  # the abandoned error never surfaced


def test_a_result_nobody_collected_before_stop_is_dropped(radio, make):
    adapter = make()
    timed_poll(adapter)
    adapter._job.thread.join(5)
    adapter.stop()
    assert radio.calls.count("close") == 1 and adapter.health.events_emitted == 0
    assert timed_poll(adapter) == []  # a new measurement, not the old result
    assert finish(adapter) and radio.devices == 2


def test_repeats_are_removed_and_the_factor_learned_across_measurements(radio, make):
    radio.repeat = 4
    adapter = make()
    events = finish(adapter)
    assert all(e.quality == {"score": 0.8, "flags": ["uncalibrated", "rate_corrected"]} for e in events)
    assert adapter.health.resource["repeat_factor"] == 4 and adapter._factors["ism"] == (4, 0)
    assert radio.calls.count("activate") == 2  # found, then read again longer
    radio.calls.clear()
    assert finish(adapter, T0 + timedelta(seconds=60))
    assert radio.calls.count("activate") == 1  # learned


def node_for(adapter, **kw):
    """A node around `adapter`, and the events it put in its spool."""
    from signalweave_edge.node import EdgeNode
    from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
    from signalweave_edge.spool import Spool
    from signalweave_edge.transport import Transport

    class Link(Transport):  # accepts everything and sends nothing
        def publish(self, topic, payload, token=None):
            pass

    spool = Spool(":memory:")
    node = EdgeNode("n", [adapter], PrivacyFilter(PrivacyPolicy("production"), "n"), spool, Link(), **kw)
    spooled: list[dict] = []
    enqueue = spool.enqueue

    def note(event, **how):
        spooled.append(event.to_dict())
        enqueue(event, **how)

    spool.enqueue = note
    node.start()
    return node, spooled


def health(spooled):
    return [(e["metadata"]["state"], e["metadata"].get("started", False))
            for e in spooled if e["event_type"] == "sensor.health"]


def tick_until(node, spooled, event_type, when, limit=10.0):
    end = time.monotonic() + limit
    while not any(e["event_type"] == event_type for e in spooled):
        assert time.monotonic() < end
        node.tick(when)
        time.sleep(0.01)


def test_no_ok_heartbeat_before_the_first_measurement(radio, make):
    radio.open_wait = threading.Event()
    adapter = make()
    node, spooled = node_for(adapter)
    for i in range(3):
        node.tick(T0 + timedelta(seconds=i))
    assert health(spooled) == [] and not adapter.ready
    radio.open_wait.set()
    tick_until(node, spooled, "rf.band_power", T0 + timedelta(seconds=3))
    assert health(spooled) == [("ok", True)]


def test_switched_on_again_the_radio_says_ok_after_it_has_measured(radio, make):
    adapter = make()
    node, spooled = node_for(adapter)
    tick_until(node, spooled, "rf.band_power", T0)
    node._set_enabled(adapter, False, T0 + timedelta(seconds=1))
    assert node._set_enabled(adapter, True, T0 + timedelta(seconds=2)) == []
    spooled.clear()
    radio.mode = "stall"
    node.tick(T0 + timedelta(seconds=3))  # starts at once, not a period after the last one
    assert health(spooled) == [] and adapter._job is not None
    adapter._job.thread.join(5)
    radio.mode = "ok"
    node.tick(T0 + timedelta(seconds=4))  # the failure
    assert health(spooled) == [("degraded", False)]
    node.tick(T0 + timedelta(seconds=1000))  # quiet long past the settle time, but nothing measured yet
    assert health(spooled) == [("degraded", False)]
    tick_until(node, spooled, "rf.band_power", T0 + timedelta(seconds=1001))
    assert health(spooled)[1:] == [("recovered", False), ("ok", True)]


def test_bands_measured_before_a_failed_one_reach_the_spool(radio, make):
    adapter = make(bands=BANDS + [{"name": "other", "center_hz": 433e6, "sample_rate": 2e6}])
    node, spooled = node_for(adapter)

    def set_frequency(direction, channel, hz):
        radio.mode = "error" if hz == 433e6 else "ok"

    node.tick(T0)
    adapter._job.thread.join(5)
    node.tick(T0)
    spooled.clear()
    adapter._source._dev.setFrequency = set_frequency
    node.tick(T0 + timedelta(seconds=60))
    adapter._job.thread.join(5)
    node.tick(T0 + timedelta(seconds=60))
    assert [(e["event_type"], e["metadata"].get("band")) for e in spooled] == [
        ("sensor.health", None), ("rf.band_power", "ism"), ("rf.spectrum", "ism")]
    assert health(spooled) == [("degraded", False)] and spooled[0]["metadata"]["error"] == "OSError"
    node.tick(T0 + timedelta(seconds=61))
    assert adapter._job is None  # the next try is a period later


def test_a_band_that_always_fails_reaches_failed_with_a_period_above_the_settle_time(radio, make):
    adapter = make(period_s=300, bands=BANDS + [{"name": "other", "center_hz": 433e6, "sample_rate": 2e6}])
    node, spooled = node_for(adapter)
    broken = True

    def set_frequency(direction, channel, hz):
        radio.mode = "error" if broken and hz == 433e6 else "ok"

    original = radio.module.Device.__init__

    def init(device, args):
        original(device, args)
        device.setFrequency = set_frequency

    radio.module.Device.__init__ = init

    def run(start, stop):
        for s in range(start, stop, 10):  # quiet polls in between, well past the 120 s settle time
            node.tick(T0 + timedelta(seconds=s))
            if adapter._job:
                adapter._job.thread.join(5)
                node.tick(T0 + timedelta(seconds=s))

    run(0, 3000)
    assert health(spooled) == [("degraded", False), ("failed", False)]
    assert adapter.health.state == "failed" and adapter.health.consecutive_failures == 10
    assert sum(e["event_type"] == "rf.band_power" for e in spooled) == 10  # the good band still arrives
    spooled.clear()
    broken = False
    run(3000, 3200)
    assert health(spooled) == [("recovered", False), ("ok", True)]
    assert adapter.health.state == "running" and adapter.health.consecutive_failures == 0


def test_a_node_tick_is_not_held_by_a_dead_radio(radio, make):
    radio.mode = "stall"
    adapter = make()
    node, _ = node_for(adapter)
    end = time.monotonic() + 10
    while adapter.health.state != "degraded" and time.monotonic() < end:
        began = time.monotonic()
        node.tick(T0)
        assert time.monotonic() - began < PROMPT_S
        time.sleep(0.05)
    assert adapter.health.state == "degraded" and "TimeoutError" in adapter.health.last_error
    node.tick(T0)  # the retry is running: still not recovered
    assert adapter.health.state == "degraded" and adapter.health.consecutive_failures >= 1


@pytest.mark.parametrize("fault", ["open", "read"])
def test_a_radio_that_stays_broken_is_tried_once_per_period_and_is_not_ready(radio, make, fault):
    adapter = make()
    assert timed_poll(adapter) == []
    adapter._job.thread.join(5)
    assert timed_poll(adapter, T0 + timedelta(seconds=1))  # a good round first
    assert adapter.ready
    radio.open_error, radio.mode = fault == "open", "error"
    adapter._close()
    opens, failures = radio.devices, 0
    for second in range(2, 62):  # one minute, a poll every second
        when = T0 + timedelta(seconds=second)
        try:
            timed_poll(adapter, when)
        except (OSError, RuntimeError):
            failures += 1
        if adapter._job:
            adapter._job.thread.join(5)
        if failures:
            assert not adapter.ready
    assert failures >= 1 and radio.devices - opens <= 3  # the first failure is retried at once, then a period apart
