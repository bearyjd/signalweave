"""Only synthetic TPV messages and disposable local journals."""
import json
from datetime import timedelta
from uuid import uuid4

import pytest
from signalweave_adapter_gps import GpsdGps
from signalweave_analytics.portable import HomeZone
from signalweave_api import journeys as j
from signalweave_api.journey_gps import Follower, read_zone
from signalweave_events import format_ts
from test_portable import START, tpv


class Fake(GpsdGps):
    def __init__(self):
        super().__init__("gps", "test", {"position": False})
        self.t = 0
        self.after = None

    def _poll(self, now):
        if self.msg is None:
            raise OSError
        self._handle(json.dumps(self.msg).encode(), now)
        if self.after:
            self.after()


@pytest.fixture
def rig(tmp_path):
    path = tmp_path / "private"
    j.provision(path)
    adapter = Fake()

    def boot():
        return Follower(path, HomeZone(0, 0, 50), adapter, lambda: adapter.t)

    worker = boot()

    def send(t, lon=0, speed=0, *, mode=3, restart=False, lost=False):
        nonlocal worker
        if restart:
            worker = boot()
        adapter.t = t
        adapter.msg = None if lost else tpv(t, lon=lon, lat=0, speed=speed, mode=mode)
        worker.step(START + timedelta(seconds=t))

    def view(t, action=None, reports=None):
        now = START + timedelta(seconds=t)
        with j.transaction(path, now) as db:
            if action:
                cmd = dict(action=action, id=str(uuid4()))
                if action in j.CONTROLS:
                    cmd["revision"] = j._current(db)[0]
                j.apply(db, now, cmd)
            if reports:
                j.apply(db, now, {"reports": reports})
            return j.snapshot(db, now)

    return path, adapter, send, view


def test_auto_round_trip_restart_and_late_marks(rig):
    path, adapter, send, view = rig
    for t in range(0, 61, 10):
        send(t, 0.002 + t * 0.00007, 8)
    first = view(60)
    assert first["state"] == "active" and first["gps"]["mode"] == "vehicular"
    assert [e["action"] for e in first["entries"]] == ["start"]
    assert first["gps"]["coverage"] == [dict(since=j._stamp(START + timedelta(seconds=30)),
                                               until=j._stamp(START + timedelta(seconds=60)),
                                               segment=1, mode="vehicular")]
    assert view(75)["gps"]["mode"] == "vehicular" and view(76)["gps"]["mode"] is None
    send(80, lost=True)
    assert view(80)["gps"]["last_fix"] is None
    for t in range(90, 691, 10):
        send(t, restart=t == 90)
        if t == 210:
            reports = [dict(action="mark", id=str(uuid4()), at=format_ts(START + timedelta(seconds=x)))
                       for x in (45, 75, 195)]
            result = view(t, reports=reports)
            assert result["revision"] == first["revision"]
            assert result["reasons"] == ["owner_marks_in_separate_segments"]
            assert view(t, reports=reports)["entries"] == result["entries"]
    assert adapter.health.state == "stopped"
    done = view(690)
    assert done["state"] == "idle" and done["gps"]["armed"]
    assert [e["action"] for e in done["entries"]] == ["start", "mark", "mark", "mark", "end"]
    assert [e.get("segment") for e in done["entries"] if e["action"] == "mark"] == [1, None, 2]
    assert done["entries"][3]["separate_marks"]
    assert b"0.0062" not in path.read_bytes()
    assert view(690 + 72 * 3600)["gps"]["coverage"] == []


def test_manual_controls_win(rig):
    _, adapter, send, view = rig
    view(0, "start")
    send(1)
    adapter.after = lambda: view(2, "pause")
    send(2)
    assert adapter.health.state == "stopped"
    adapter.after = None
    send(3)
    assert adapter.health.state == "stopped"
    paused = view(4, "mark")
    assert paused["state"] == "paused" and paused["gps"]["last_fix"] is None
    assert len(paused["gps"]["coverage"]) == 1
    assert paused["gps"]["coverage"][0]["until"] == j._stamp(START + timedelta(seconds=1))
    view(5, "resume")
    send(6)
    assert len(view(6)["gps"]["coverage"]) == 2
    view(7, "end")
    for t in range(10, 61, 10):
        send(t, t * 0.00007, 8, restart=t == 10)
    assert view(61)["state"] == "idle" and not view(61)["gps"]["armed"]
    assert view(62, "start")["gps"]["armed"]
    send(63)
    assert view(63)["gps"]["mode"] == "stationary"


def test_local_zone_permissions(tmp_path):
    path = tmp_path / "home.json"
    path.write_text('{"lat": 0, "lon": 0, "radius_m": 50}')
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        read_zone(path)
    path.chmod(0o600)
    assert read_zone(path).radius == 50
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(PermissionError):
        read_zone(link)
    for bad in ("[]", '{"lat":3}'):
        path.write_text(bad)
        with pytest.raises(ValueError):
            read_zone(path)


def test_resume_filters_and_preserves_original_stop(rig):
    _, adapter, send, view = rig
    view(0, "start")
    for t in range(0, 111, 10):
        send(t)
    assert view(110, "mark")["gps"]["mode"] == "stopped"
    view(111, "pause")
    view(115, "resume")
    send(116)
    assert adapter._portable.not_before == START + timedelta(seconds=115)
    for t in range(120, 231, 10):
        send(t, restart=t == 120)
    result = view(230, "mark")
    assert result["reasons"] == []
    assert result["gps"]["coverage"][-1]["segment"] == 2
    assert result["gps"]["mode"] == "stopped"


def test_gap_within_one_poll(rig):
    _, adapter, send, view = rig
    view(0, "start")
    send(1)

    def recover():
        adapter.t = 4
        adapter._handle(json.dumps(tpv(4, lat=0, lon=0)).encode(), START + timedelta(seconds=4))

    adapter.after = recover
    send(4 - 0.1, mode=1)
    assert len(view(5)["gps"]["coverage"]) == 2
