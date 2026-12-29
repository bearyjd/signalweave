"""Synthetic positions, including uncertainty straddling the home boundary."""
from math import radians

import pytest
from signalweave_analytics import portable
from signalweave_analytics.journey import Journey
from test_portable import feed


@pytest.mark.parametrize("lat,lon,radius", [(-91, 0, 50), (91, 0, 50), (0, -181, 50), (0, 181, 50),
                                            (0, 0, 29), (0, 0, 5001), (0, True, 50)])
def test_zone_invalid(lat, lon, radius):
    with pytest.raises(ValueError):
        portable.HomeZone(lat, lon, radius)


def test_boundary_margins(monkeypatch):
    zone = portable.HomeZone(12, -43, 30)
    assert zone._center == (radians(12), radians(-43))
    monkeypatch.setattr(portable, "_distance", lambda center, point: point)
    assert not zone.departed
    for t in (0, 30):
        assert not zone.observe(53, 3, 0, t)
    assert not zone.departed
    zone.observe(54, 3, 0, 31)
    zone.observe(54, 3, 0, 60)
    assert not zone.departed
    zone.observe(53, 3, 0, 61)
    zone.observe(54, 3, 0, 62)
    assert not zone.departed
    zone.observe(54, 3, 0, 92)
    assert zone.departed
    for t, dist, speed in [(93, 27, 0), (692, 28, 0), (693, 27, 0), (1292, 27, 0.5), (1293, 27, 0), (1892, 27, 0)]:
        assert not zone.observe(dist, 3, speed, t)
    assert zone.observe(27, 3, 0, 1893)
    zone.reset_dwell()
    assert not zone.observe(27, 3, 0, 1894)


def test_return_needs_uninterrupted_coverage():
    trip = Journey()
    trip.control(0, "start")
    gps = portable.PortableGPS(trip, zone=portable.HomeZone(0, 0, 50))
    for t in range(10, 1261, 10):
        feed(gps, t, speed=0, lat=0, lon=0.002 if t <= 40 else 0, mode=1 if t == 650 else 3)
        assert trip.ended is (t == 1260)
    assert trip.mode == "home"


def test_reject_fixes_collected_during_pause():
    from datetime import timedelta

    from test_portable import START

    gps = portable.PortableGPS(Journey())
    gps.not_before = START + timedelta(seconds=10)
    feed(gps, 11, delay=2)
    assert not gps.trip.covered
    feed(gps, 12, delay=2)
    assert gps.trip.covered


def test_no_departure_without_continuous_fixes():
    zone = portable.HomeZone(0, 0, 50)
    assert zone.observe((0, radians(1)), 3, 0, 0) is False
    gps = portable.PortableGPS(Journey(), zone=zone)
    for t in (0, 10, 20, 40):
        feed(gps, t, lat=0, lon=1)
    assert not zone.departed
