from datetime import datetime, timedelta, timezone

import pytest
from signalweave_adapter_sdr.summary import SummaryAdapter
from signalweave_events import validate_event
from signalweave_events.privacy import violation

NOW = datetime(2026, 12, 29, tzinfo=timezone.utc)
VALUES = dict(band="test", calibrated=True, power=-75, floor=-89, occupancy=0.3)


def test_valid_reading():
    adapter = SummaryAdapter("radio", "pico", synthetic=True)
    adapter.start()
    assert adapter.capabilities().event_types == ("rf.band_power", "sensor.health")
    assert adapter.capabilities().timestamp_precision_ms == 1000
    assert adapter.poll(NOW) == [] and not adapter.ready
    assert adapter.offer(NOW, "summary-test", **VALUES)
    event, = adapter.poll(NOW)
    assert event.event_type == "rf.band_power" and adapter.ready
    assert event.metadata == dict(band="test", power_dbm=-75, noise_floor_dbm=-89, occupancy=0.3)
    assert event.provenance["synthetic"] and event.event_id == "summary-test"
    assert event.quality == {"score": 1, "flags": []} and event.timestamp_uncertainty_ms == 1000
    assert not validate_event(event.to_dict()) and not violation(event.to_dict())
    assert adapter.health.events_emitted == 1


@pytest.mark.parametrize("extra,flags", [
    ({"overflow": True}, ["overflow"]), ({"suspect": True}, ["rate_suspect"]),
    ({"calibrated": False}, ["uncalibrated"]),
    ({"calibrated": False, "overflow": True, "suspect": True}, ["uncalibrated", "overflow", "rate_suspect"])])
def test_diagnostic_only(extra, flags):
    adapter = SummaryAdapter("radio", "pico", synthetic=True)
    adapter.start()
    assert adapter.offer(NOW, "summary-test", **(VALUES | extra))
    event, = adapter.poll(NOW)
    assert event.event_type == "sensor.health" and event.metadata == {"state": "degraded"}
    assert event.quality == {"score": 0, "flags": flags} and not adapter.ready
    assert not validate_event(event.to_dict()) and not violation(event.to_dict())


@pytest.mark.parametrize("extra", [{"power": float("nan")}, {"power": True}, {"floor": float("inf")},
                                   {"occupancy": 1.1}, {"occupancy": -0.1}, {"calibrated": 1},
                                   {"band": "aa:bb:cc:dd:ee:ff"}, {"band": "not a label"}])
def test_refusals(extra, caplog):
    adapter = SummaryAdapter("radio", "pico", synthetic=True)
    adapter.start()
    assert adapter.offer(NOW, "summary-test", **(VALUES | extra)) is False
    assert not adapter.poll(NOW) and not caplog.text


def test_queue_bounds():
    adapter = SummaryAdapter("radio", "pico", synthetic=True)
    adapter.start()
    assert adapter.offer(NOW, "", **VALUES) is False
    for i in range(64):
        assert adapter.offer(NOW, f"summary-{i}", **(VALUES | {"occupancy": i % 2}))
    assert adapter.offer(NOW, "too-many", **VALUES) is False
    assert adapter.dropped == 1
    assert len(adapter.poll(NOW)) == 16


def test_source_and_time():
    with pytest.raises(ValueError):
        SummaryAdapter("radio", "pico", synthetic="yes")
    adapter = SummaryAdapter("radio", "pico", synthetic=True)
    adapter.start()
    assert adapter.offer(None, "summary-test", **VALUES) is False
    assert adapter.offer(NOW.replace(tzinfo=None), "summary-test", **VALUES) is False
    assert adapter.offer(NOW, None, **VALUES) is False
    assert adapter.offer(NOW, "summary-test", **(VALUES | {"band": None})) is False
    assert adapter.offer(NOW, "summary-test", **(VALUES | {"calibrated": "true"})) is False
    assert adapter.offer(NOW, "a" * 65, **VALUES) is False
    assert adapter.offer(NOW, "summary-test", **(VALUES | {"band": "not-allowed!"}), overflow=True) is False
    assert adapter.offer(NOW, "summary-test", **(VALUES | {"power": 1001})) is False
    assert adapter.offer(NOW, "summary-test", **(VALUES | {"power": -1001})) is False
    assert adapter.offer(NOW, "summary-test", **(VALUES | {"power": 1000, "floor": -1000}), overflow=True)
    assert adapter.poll(NOW) and adapter.fault_pending
    assert not adapter.poll(NOW) and not adapter.fault_pending


def test_identifier_shaped_id_blocked():
    adapter = SummaryAdapter("radio", "pico", synthetic=True)
    adapter.start()
    assert adapter.offer(NOW, "123456789012345", **VALUES) is False
    assert adapter.poll(NOW) == []

def test_stop_disables_input_and_old_reports_do_not_recover_the_sensor():
    adapter = SummaryAdapter("radio", "pico", synthetic=True)
    assert adapter.offer(NOW, "before-start", **VALUES) is False
    assert adapter.poll(NOW) == []
    adapter.start()
    assert adapter.health.state == "running"
    assert adapter.offer(NOW, "pending-one", **VALUES)
    assert adapter.offer(NOW, "pending-two", **VALUES)
    adapter.start()
    adapter.stop()
    adapter.stop()
    assert adapter.health.state == "stopped" and adapter.dropped == 2
    assert adapter.offer(NOW, "after-stop", **VALUES) is False
    adapter.start()
    assert adapter.poll(NOW) == [] and not adapter.ready
    adapter.set_moving(True)
    for seconds in (-16, -15, 0, 1):
        assert adapter.offer(NOW + timedelta(seconds=seconds), f"reading-{seconds}", **VALUES)
    adapter.set_moving(False)
    events = adapter.poll(NOW)
    assert [e.event_id for e in events] == ["reading--15", "reading-0"]
    assert all(e.metadata["moving"] for e in events)
    assert adapter.ready and adapter.dropped == 4
    adapter.stop()
    assert not adapter.ready


def test_restart_during_offer(monkeypatch):
    from signalweave_adapter_sdr import summary

    adapter = SummaryAdapter("radio", "pico", synthetic=True)
    adapter.start()
    validate = summary.validate_event

    def restart(data):
        adapter.stop()
        adapter.start()
        return validate(data)

    monkeypatch.setattr(summary, "validate_event", restart)
    assert adapter.offer(NOW, "during-restart", **VALUES) is False
    assert adapter.poll(NOW) == []
