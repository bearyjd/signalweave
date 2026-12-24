"""Tests that kill the mutants of walktest.py that the first tests let live (scripts/mutants_new_modules.py)."""
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService, walktest
from signalweave_core.walktest import WalkTests
from test_walktest import put, seen

T0 = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
S = timedelta(seconds=1)
REP = {("n", "c"): ["A", "B"]}


def started(core, zones=("A", "B"), node="n", sensor="c", now=T0):
    w = WalkTests(core)
    w.start(node, sensor, list(zones), now, "admin")
    return w


def one(w, now, rep=None):
    return w.results(now, rep or REP)[0]


def test_the_limits_are_the_documented_ones():
    assert (walktest.WALK_SECONDS, walktest.KEEP_SECONDS, walktest.MAX_TESTS, walktest.COUNT_CAP,
            walktest.MAX_LAG_S, walktest.MAX_WALKED) == (300, 86400, 16, 999, 120, 64)


def test_the_walk_runs_for_exactly_five_minutes():
    w = started(CoreService())
    r = one(w, T0 + 100.5 * S)
    assert r["state"] == "running" and r["seconds_left"] == 199
    r = one(w, T0 + 299 * S)
    assert r["state"] == "running" and r["seconds_left"] == 1
    r = one(w, T0 + 299.9 * S)
    assert r["state"] == "running" and r["seconds_left"] == 0
    r = one(w, T0 + 300 * S)
    assert r["state"] == "finished" and r["seconds_left"] == 0
    assert one(w, T0)["seconds_left"] == 300


def test_a_stopped_test_is_finished_with_no_time_left_and_cannot_be_stopped_twice():
    core = CoreService()
    w = started(core)
    assert w.stop("n", "c", T0 + 10 * S, "admin") is True
    r = one(w, T0 + 20 * S)
    assert r["state"] == "finished" and r["seconds_left"] == 0
    assert w.stop("n", "c", T0 + 30 * S, "admin") is False
    assert w.stop("n", "nothing", T0 + 30 * S, "admin") is False
    w2 = started(CoreService())
    assert w2.stop("n", "c", T0 + 300 * S, "admin") is False  # already over by itself
    assert w2.stop("n", "c", T0 + 299 * S, "admin") is True


def test_a_test_is_kept_for_a_day_and_not_a_second_more():
    w = started(CoreService())
    assert len(w.results(T0 + 86399 * S, REP)) == 1
    assert w.results(T0 + 86400 * S, REP) == []
    # starting another test drops it on the way
    w.start("n", "d", ["A"], T0 + 86400 * S, "admin")
    assert [t["sensor"] for t in w._load().values()] == ["d"]


def test_start_returns_what_it_stored_and_keeps_sixteen_zones_and_sixteen_tests():
    core = CoreService()
    w = WalkTests(core)
    names = [f"Z{i:02d}" for i in range(20)] + ["Z00"]
    t = w.start("n", "c", names, T0, "admin")
    assert t["zones"] == names[:16] and t["by"] == "admin" and t["started"] == "2026-12-18T12:00:00Z"
    assert t["end_row"] is None and t["stopped"] is None and t["start_row"] == 0
    for i in range(20):
        w.start("n", f"c{i:02d}", ["A"], T0 + i * S, "admin")
    left = sorted(v["sensor"] for v in w._load().values())
    assert len(left) == 16 and left == [f"c{i:02d}" for i in range(4, 20)]  # the oldest four went


def test_a_camera_with_no_zones_cannot_be_walked():
    w = WalkTests(CoreService())
    with pytest.raises(ValueError):
        w.start("n", "c", [], T0, "admin")
    assert w._load() == {}


def test_the_audit_record_names_the_test_and_cuts_long_names():
    core = CoreService()
    w = WalkTests(core)
    node, sensor = "n" * 70, "s" * 70
    w.start(node, sensor, ["A", "B", "B"], T0, "admin")
    w.stop(node, sensor, T0 + 5 * S, "root")
    log = [(k, d) for _, k, d in core.audit_log() if k.startswith("walktest")]
    assert log == [("walktest.started", {"by": "admin", "node": "n" * 64, "sensor": "s" * 64, "zones": 3}),
                   ("walktest.stopped", {"by": "root", "node": "n" * 64, "sensor": "s" * 64})]


def test_nothing_is_audited_when_the_state_cannot_be_saved(monkeypatch):
    core = CoreService()
    w = WalkTests(core)

    def boom(_):
        raise RuntimeError("disk full")
    monkeypatch.setattr(w, "_save", boom)
    with pytest.raises(RuntimeError):
        w.start("n", "c", ["A"], T0, "admin")
    assert not [k for _, k, _ in core.audit_log() if k.startswith("walktest")]
    monkeypatch.undo()
    w.start("n", "c", ["A"], T0, "admin")
    monkeypatch.setattr(w, "_save", boom)
    with pytest.raises(RuntimeError):
        w.stop("n", "c", T0 + 5 * S, "admin")
    assert [k for _, k, _ in core.audit_log() if k.startswith("walktest")] == ["walktest.started"]


def test_the_state_is_written_under_the_walktest_lock():
    core = CoreService()
    calls = []
    real = core.storage.begin_write
    w = WalkTests(core)
    core.storage.begin_write = lambda name: (calls.append((name, len(w._load()))) if name == "walktest" else None,
                                             real(name))[1]
    w.start("n", "c", ["A", "B"], T0, "admin")
    assert calls == [("walktest", 0)]  # taken before the state is written
    w.stop("n", "c", T0 + 5 * S, "admin")
    assert calls == [("walktest", 0), ("walktest", 1)]


def test_an_event_is_in_the_walk_up_to_the_end_by_receipt_and_up_to_two_minutes_stale_by_its_own_stamp():
    core = CoreService()
    w = started(core)
    seen(core, "n", "c", "A", T0 - 120 * S, T0 + 1 * S)  # stamped exactly the lag before the start: counted
    seen(core, "n", "c", "A", T0 - 121 * S, T0 + 2 * S)  # a second older: a replay
    seen(core, "n", "c", "B", T0, T0 + 300 * S)  # received exactly at the end: counted
    seen(core, "n", "c", "B", T0, T0 + 301 * S)  # a second after: not
    r = one(w, T0 + 400 * S)
    assert [(z["zone"], z["count"]) for z in r["zones"]] == [("A", 1), ("B", 1)]


def test_a_count_stops_at_999():
    core = CoreService()
    w = started(core)
    for _ in range(1002):
        seen(core, "n", "c", "A", T0, T0 + 1 * S)
    r = one(w, T0 + 10 * S)
    assert [(z["zone"], z["count"]) for z in r["zones"]] == [("A", 999), ("B", 0)]


def test_events_of_other_kinds_zones_and_cameras_do_not_count_and_a_stopped_walk_ends_at_its_last_event():
    core = CoreService()
    w = started(core)
    seen(core, "n", "c", "A", T0, T0 + 1 * S)
    seen(core, "n", "other", "B", T0, T0 + 1 * S)
    seen(core, "n", "c", "Elsewhere", T0, T0 + 1 * S)
    w.stop("n", "c", T0 + 5 * S, "admin")
    seen(core, "n", "c", "B", T0, T0 + 6 * S)  # after the stop
    r = one(w, T0 + 10 * S)
    assert [(z["zone"], z["count"], z["seen"]) for z in r["zones"]] == [("A", 1, True), ("B", 0, False)]
    assert [z["zone"] for z in one(w, T0 + 10 * S, {("n", "c"): ["A"]})["zones"]] == ["A"]  # B is masked or removed
    assert w.results(T0 + 10 * S, {}) [0]["zones"] == []


def test_an_unreadable_timestamp_is_never_fresh():
    t = T0 - 120 * S
    assert WalkTests._fresh("not a time", t) is False
    assert WalkTests._fresh("2026-12-18T11:58:00Z", t) is True and WalkTests._fresh("2026-12-18T11:57:59Z", t) is False


def test_a_silent_finished_walk_blames_the_camera_and_a_partly_silent_one_the_zone():
    core = CoreService()
    put(core, "n", "c", "sensor.health", T0 - 60 * S, {"state": "ok"})
    w = started(core)
    quiet = one(w, T0 + 301 * S)
    assert all(z["what"] == walktest.NOT_SEEN_ALL[0] and z["fix"] == walktest.NOT_SEEN_ALL[1] for z in quiet["zones"])
    assert not any("what" in z for z in one(w, T0 + 10 * S)["zones"])  # still running: no verdict yet
    seen(core, "n", "c", "A", T0, T0 + 5 * S)
    r = one(w, T0 + 301 * S)
    assert "what" not in r["zones"][0]
    assert (r["zones"][1]["what"], r["zones"][1]["fix"]) == walktest.ZONE_EMPTY
