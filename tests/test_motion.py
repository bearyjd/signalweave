"""The node can tell that it moves (ADR-0046). Synthetic only: no receiver and no radio is used."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_adapter_gps import GpsdGps, SimGps
from signalweave_adapter_gps.gpsd import Motion
from signalweave_adapter_sdr import SimSdr, SpectrumAdapter
from signalweave_edge.node import EdgeNode
from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
from signalweave_edge.spool import Spool
from signalweave_edge.transport import MemoryTransport
from signalweave_events import validate_event
from signalweave_events.privacy import permitted
from test_gpsd_adapter import NOW, TPV, FakeGpsd

LATER = datetime(2026, 1, 5, 13, tzinfo=timezone.utc)


def at(seconds: float) -> datetime:
    return NOW + timedelta(seconds=seconds)


def test_a_change_of_state_has_to_hold():
    m = Motion({})
    assert not m.see(20, at(0)) and m.moving is None  # one fast report is not a journey
    assert m.see(20, at(20)) and m.moving is True
    assert not m.see(0, at(30)) and m.moving is True  # a red light
    assert not m.see(15, at(60))
    assert not m.see(0, at(100)) and not m.see(0, at(279))
    assert m.see(0, at(280)) and m.moving is False


def test_no_speed_and_a_speed_in_between_change_nothing():
    m = Motion({"moving_after_s": 0, "still_after_s": 0})
    assert not m.see(None, at(0)) and m.moving is None
    assert m.see(3, at(1))
    for speed in (None, "fast", True, 1.7):
        assert not m.see(speed, at(2)) and m.moving is True


def test_an_interruption_starts_the_wait_again():
    m = Motion({})
    m.see(20, at(0))
    m.see(None, at(10))
    assert not m.see(20, at(21)) and m.moving is None


@pytest.mark.parametrize("config", [{"still_speed_mps": 5}, {"moving_after_s": -1}, {"still_speed_mps": 0}])
def test_bad_thresholds_are_refused(config):
    with pytest.raises(ValueError):
        Motion(config)


def test_motion_takes_true_or_false_only():
    with pytest.raises(ValueError):
        GpsdGps("g", "n", {"motion": "yes"})


@pytest.fixture
def gpsd():
    g = FakeGpsd()
    yield g
    g.close()


def test_gpsd_tells_moving_without_a_position(gpsd):
    a = gpsd.adapter(motion=True, position=False, moving_after_s=0)
    assert a.poll(NOW) == []
    gpsd.accept()
    gpsd.send({**TPV, "speed": 12.0})
    events = []
    for n in range(50):  # until the lines have arrived
        events = a.poll(at(n / 1000))
        if events:
            break
    (e,) = events
    assert e.metadata["moving"] is True and "lat" not in e.metadata and a.moving is True
    assert validate_event(e.to_dict()) == [] and permitted(e.to_dict(), "production") is None
    a.stop()
    assert a.moving is None


def test_without_motion_nothing_is_said(gpsd):
    a = gpsd.adapter()
    a.poll(NOW)
    gpsd.accept()
    gpsd.send({**TPV, "speed": 12.0})
    events = []
    for n in range(50):
        events = a.poll(at(n / 1000))
        if events:
            break
    assert "moving" not in events[0].metadata and a.moving is None


def node_with(*adapters) -> EdgeNode:
    return EdgeNode("n", list(adapters), PrivacyFilter(PrivacyPolicy(), "n"), Spool(":memory:"), MemoryTransport())


def spooled(node: EdgeNode, prefix: str) -> list[dict]:
    sent = [json.loads(payload) for _, payload in node.transport.log]
    return [e for e in sent if e["event_type"].startswith(prefix)]


def test_radio_readings_from_the_road_are_marked_and_no_others():
    gps = SimGps("n-gps", "n", {"motion": True, "moving": True, "period_s": 1})
    sdr = SimSdr("n-sdr", "n", {"period_s": 1})
    node = node_with(gps, sdr)
    node.start()
    node.tick(NOW)
    node.tick(at(5))
    readings = spooled(node, "rf.")
    assert node.moving and readings and all(e["metadata"]["moving"] is True for e in readings)
    assert all(permitted(e, "production") is None for e in readings)


def test_a_node_without_motion_writes_what_it_always_wrote():
    node = node_with(SimGps("n-gps", "n", {"period_s": 1}), SimSdr("n-sdr", "n", {"period_s": 1}))
    node.start()
    node.tick(NOW)
    node.tick(at(5))
    assert not node.moving
    assert not any("moving" in e["metadata"] for e in spooled(node, ""))


def test_a_lost_fix_keeps_the_mode_and_a_sensor_switched_off_ends_it():
    gps = SimGps("n-gps", "n", {"motion": True, "moving": True})
    node = node_with(gps)
    node.start()
    node.tick(NOW)
    assert node.moving
    gps.moving = None
    node.tick(at(1))
    assert node.moving
    node.disabled.add("n-gps")
    node.tick(at(2))
    assert not node.moving


def test_the_radio_takes_its_moving_settings_and_gives_them_up():
    mobile = {"period_s": 5, "bands": [{"name": "road", "center_hz": 915e6, "sample_rate": 2e6}]}
    home = [{"name": "home", "center_hz": 433e6, "sample_rate": 2e6}]
    a = SpectrumAdapter("s", "n", {"source": "synthetic", "bands": home, "period_s": 600, "spectrum_bins": 0,
                                   "mobile": mobile})
    a.start()
    assert [e.metadata["band"] for e in a.poll(NOW)] == ["home"]
    a.set_moving(True)
    assert [e.metadata["band"] for e in a.poll(at(1))] == ["road"]  # at once
    assert a.poll(at(3)) == [] and a.poll(at(6))
    a.set_moving(False)
    assert [e.metadata["band"] for e in a.poll(at(7))] == ["home"]
    assert a.poll(at(60)) == []


@pytest.mark.parametrize("mobile", [{"source": "file"}, {"bands": []}, [1], {"bands": [{"name": "No Good"}]}])
def test_a_bad_mobile_table_is_refused(mobile):
    with pytest.raises(ValueError):
        SpectrumAdapter("s", "n", {"source": "synthetic", "mobile": mobile})
