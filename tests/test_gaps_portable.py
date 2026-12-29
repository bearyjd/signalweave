"""Boundary conditions for the transient GPS evaluator."""
from datetime import timedelta

import pytest
from signalweave_analytics import portable
from signalweave_analytics.journey import Journey
from test_portable import START, feed, tpv


def test_zero_quality_and_time_boundaries():
    gps = portable.PortableGPS(Journey())
    for elapsed in (0, 1):
        data = tpv(elapsed, track=0, epx=0, epy=0, speed=0)
        del data["eph"]
        gps.observe(data, START + timedelta(seconds=elapsed), elapsed)
        assert gps.quality["accuracy_m"] == 0 and gps.quality["heading_deg"] == 0
    for elapsed in (1, 0, float("nan")):
        gps.observe(tpv(2, mode=1), START, elapsed)
        assert gps.quality["valid"]
    gps.observe(tpv(2, eph=1), START + timedelta(seconds=3), 2)
    assert gps.quality["accuracy_m"] == 0
    gps.trip.control(3, "start")
    feed(gps, 4, delay=2)
    assert gps.trip.received == 3
    assert not gps.quality["valid"]


@pytest.mark.parametrize("distance,expected", [(106, True), (106.1, False)])
def test_speed_plus_both_errors(monkeypatch, distance, expected):
    gps = portable.PortableGPS(Journey())
    feed(gps, 10)
    monkeypatch.setattr(portable, "_distance", lambda a, b: distance)
    feed(gps, 11)
    assert gps.trip.covered is expected


def test_max_gap_and_home():
    gps = portable.PortableGPS(Journey())
    feed(gps, 0)
    feed(gps, 15, lat=-40)
    assert not gps.trip.covered
    gps.trip.control(16, "start")
    for t in range(20, 621, 10):
        gps.observe(tpv(t, speed=0), START + timedelta(seconds=t), t, home=True)
    assert gps.trip.ended
    assert gps.quality == {"source": "gpsd", "valid": False}


def test_reboot_after_gap_rejects_measurements_before_reboot():
    trip = Journey()
    gps = portable.PortableGPS(trip)
    feed(gps, 50)
    gps.tick(70)
    gps = portable.PortableGPS(trip, restart_at=0)
    feed(gps, 1, delay=2)
    assert not gps.quality["valid"] and not trip.covered
    assert trip.received == 70


def test_clamp_antipodal_roundoff(monkeypatch):
    from math import nextafter, pi

    # Model a platform whose square root lands a single ulp above the asin domain.
    monkeypatch.setattr(portable, "sqrt", lambda h: nextafter(1.0, 2.0))
    assert portable._distance((0, 0), (0, pi)) == pytest.approx(20_015_086.796, abs=0.001)
