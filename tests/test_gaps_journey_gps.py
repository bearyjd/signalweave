"""Synthetic GPS sequencing and local command checks."""
import json
import runpy
import sys
import time
from datetime import timedelta
from unittest.mock import Mock

import pytest
from signalweave_adapter_gps import GpsdGps
from signalweave_analytics.journey import Journey
from signalweave_api import journeys as j
from signalweave_api.journey_gps import record
from test_journey_gps import rig  # noqa: F401
from test_portable import START, tpv


def test_coverage_order_and_duration(tmp_path):
    path = tmp_path / "db"
    j.provision(path)
    with j.transaction(path, START) as db:
        trip = Journey()
        for t in (0, 15, 31):
            when = START + timedelta(seconds=t)
            assert record(db, trip, when, True)
            assert record(db, trip, when, True) is False
        assert db.execute("SELECT COUNT(*) FROM coverage").fetchone() == (2,)


def test_poll_changes_and_delay(rig):  # noqa: F811
    _, adapter, send, view = rig
    adapter.stop = Mock(wraps=adapter.stop)
    view(0, "start")
    send(1)
    assert adapter.health.state == "running"
    view(2, "pause")
    send(3)
    adapter.stop.assert_called_once()
    view(4, "resume")
    send(5)
    view(6, "pause")
    view(7, "resume")
    send(8)
    assert adapter.stop.call_count == 2
    adapter._poll = lambda now: adapter._handle(json.dumps(tpv(9, lat=0, lon=0)).encode(), now)
    send(10)
    assert view(10)["gps"]["last_fix"] == j._stamp(START + timedelta(seconds=9))
    assert adapter._portable.trip.transitions == []
    send(11)
    assert len(view(11)["gps"]["coverage"]) == 3


def test_gap_then_fix_in_same_poll(rig):  # noqa: F811
    _, adapter, send, view = rig
    view(0, "start")
    send(1)

    def poll(now):
        adapter._handle(json.dumps(tpv(2, mode=1)).encode(), now)
        adapter.t += 0.001
        adapter._handle(json.dumps(tpv(3, lat=0, lon=0)).encode(), now)

    adapter._poll = poll
    send(3)
    assert len(view(3)["gps"]["coverage"]) == 2


def test_worker_command(monkeypatch, tmp_path):
    fcntl = pytest.importorskip("fcntl")
    path, config = tmp_path / "db", tmp_path / "zone"
    j.provision(path)
    config.write_text('{"lat":0,"lon":0,"radius_m":50}')
    config.chmod(0o600)
    called = []

    def pause(seconds):
        called.append(seconds)
        raise KeyboardInterrupt

    def poll(self, now):
        assert not called
        called.append("poll")
        with path.open("rb") as other, pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    monkeypatch.setattr(sys, "argv", ["journey_gps", str(path), "--home", str(config)])
    monkeypatch.setattr(GpsdGps, "poll", poll)
    monkeypatch.setattr(GpsdGps, "stop", lambda self: called.append("stop"))
    monkeypatch.setattr(time, "sleep", pause)
    monkeypatch.delitem(sys.modules, "signalweave_api.journey_gps", raising=False)
    runpy.run_module("signalweave_api.journey_gps", run_name="__main__")
    assert called == ["poll", 1, "stop"]


def test_idle_and_active_keep_last_gap(rig):  # noqa: F811
    _, adapter, send, view = rig
    for t in (0, 10):
        if t:
            view(t, "start")
        send(t)
        send(t + 1, mode=1)
        assert adapter._portable.trip.transitions == [(t + 1, "gps_gap")]


def test_gap_survives_recovery_poll(rig):  # noqa: F811
    _, adapter, send, view = rig
    view(0, "start")
    send(1)
    send(2, mode=1)
    send(3)
    send(4)
    assert len(view(4)["gps"]["coverage"]) == 2


def test_last_transition_is_only_gap_after_loss_in_same_poll(rig):  # noqa: F811
    _, adapter, send, view = rig
    view(0, "start")

    def lose():
        adapter.t = 3
        adapter._handle(json.dumps(tpv(3, mode=1)).encode(), START + timedelta(seconds=3))

    adapter.after = lose
    send(2)
    assert adapter._portable.trip.transitions == [(3, "gps_gap")]
