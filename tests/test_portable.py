"""Transient positioning from synthetic gpsd reports."""
import json
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from math import pi, radians

import pytest
from signalweave_analytics.journey import Journey
from signalweave_analytics.portable import PortableGPS, _distance
from signalweave_events import format_ts

START = datetime(2026, 12, 29, 14, tzinfo=timezone.utc)


def tpv(t, **changes):
    return {"class": "TPV", "mode": 3, "time": format_ts(START + timedelta(seconds=t)),
            "lat": 1.234567, "lon": 2.345678, "eph": 3, "speed": 8, "provenance": {"synthetic": True}, **changes}


def feed(gps, t, *, delay=0, **changes):
    gps.observe(tpv(t - delay, **changes), START + timedelta(seconds=t), t)


def test_geometry_and_quality():
    assert _distance((0, 0), (0, pi)) == pytest.approx(20_015_086.796, abs=0.001)
    assert _distance((0, 0), (pi / 2, 0)) == pytest.approx(10_007_543.398)
    assert _distance((radians(60), radians(179.999)), (radians(60), radians(-179.999))) == pytest.approx(111.19493)
    gps = PortableGPS(Journey())
    data = tpv(-15, mode=2, epx=3, epy=4, track=360)
    del data["eph"]
    gps.observe(data, START, 0)
    assert gps.quality == dict(source="gpsd", valid=True, accuracy_m=5, speed_mps=8, heading_deg=360, age_s=15)
    assert gps.trip.last == -15
    assert "1.234567" not in json.dumps(asdict(gps.trip))
    assert "2.345678" not in json.dumps(gps.quality)


@pytest.mark.parametrize("change", [
    {"lat": True}, {"lat": -91}, {"lon": 181}, {"lat": 91}, {"lon": -181}, {"mode": 1}, {"class": "SKY"},
    {"time": "2026-12-29T14:00:00+00:00"}, {"time": None}, {"time": "badZ"},
    {"eph": 31}, {"eph": -1}, {"eph": float("nan")}, {"speed": 101}, {"speed": -1},
    {"track": 361}, {"track": -1}, {"delay": 16}, {"delay": -1},
])
def test_reject_unusable(change):
    gps = PortableGPS(Journey())
    feed(gps, 0)
    feed(gps, 20, **change)
    assert not gps.trip.covered and gps.trip.moving is None
    assert gps.quality == {"source": "gpsd", "valid": False}


def test_stop_gap_and_recovery():
    j = Journey()
    gps = PortableGPS(j)
    for t in range(0, 31, 10):
        feed(gps, t, lon=2 + t * 0.00007)
    assert j.mode == "vehicular"
    gps.tick(45)
    assert j.covered
    gps.tick(46)
    assert j.started and not j.covered and j.transitions[-1] == (45, "gps_gap")
    feed(gps, 50, lon=-180)
    assert j.covered and j.moving == 50
    feed(gps, 51, lon=0)
    assert not j.covered
    feed(gps, 52)
    assert j.control(53, "pause")
    feed(gps, 54)
    assert not gps.quality["valid"]
    assert j.control(55, "resume")
    feed(gps, 56, delay=2)
    assert not j.covered
    feed(gps, 57, delay=2)
    assert j.covered and j.last == 55
    assert j.control(58, "end")
    gps.tick(59)
    assert not gps.quality["valid"]


def test_drift_restart_and_duplicate():
    j = Journey()
    gps = PortableGPS(j)
    for t in range(0, 41, 10):
        feed(gps, t, eph=30, lon=t / 100000)
    assert j.covered and not j.started
    gps = PortableGPS(j)
    assert j.moving is None and j.fast is None
    feed(gps, 50, lon=0.0007)
    assert j.moving == 50 and not j.started
    feed(gps, 51, delay=1)
    feed(gps, 49, mode=1)
    assert j.received == 50
    gps.observe(tpv(50), START + timedelta(seconds=50), 60)
    assert j.received == 50
    gps.observe(tpv(50), START + timedelta(seconds=50), 66)
    assert not j.covered


def test_no_early_start_or_jump_across_gap():
    j = Journey()
    gps = PortableGPS(j)
    for t in (0, 10, 20, 36, 46, 56, 66):
        feed(gps, t, lon=0 if t < 36 else 1)
    assert not j.started and j.moving == 36
    feed(gps, 70, lon=1.0003)
    assert j.started


def test_delayed_fix_cannot_reverse_gap():
    j = Journey()
    gps = PortableGPS(j)
    feed(gps, 0)
    gps.tick(17)
    feed(gps, 18, delay=8)
    assert not j.covered and j.transitions == [(0, "gps_available"), (15, "gps_gap")]
    feed(gps, 19, delay=4)
    assert j.covered and j.last == 15


def test_power_loss_preserves_trip_and_order():
    j = Journey()
    j.control(800, "start")
    feed(PortableGPS(j), 850, speed=0)
    j.report("one", 855, "mark")
    gps = PortableGPS(j, restart_at=5)
    assert j.started and not j.covered and j.stopped is None and j.last is None
    assert j.transitions[-1] == (855, "gps_gap")
    assert j.control_at == j.received == gps.elapsed(5) == 855
    feed(gps, 6, delay=2)
    assert not j.covered
    feed(gps, 7)
    assert j.covered and j.last == 857
    assert j.control(gps.elapsed(8), "pause")
    gps = PortableGPS(j, restart_at=0)
    feed(gps, 1)
    assert j.paused and not j.covered and j.segment == 1
    assert j.control(gps.elapsed(2), "resume")
    assert j.reports["one"]["segment"] == 1
