"""Tests that kill the mutants of the maintenance code in attention.py that the first tests let live
(scripts/mutants_new_modules.py). Every event is synthetic."""
import pytest
from signalweave_core import CoreService
from signalweave_core.attention import MAINTENANCE_MINUTES, Attention, maintenance_text
from signalweave_events import format_ts
from test_attention_maintenance import T0, at, causes, health, report, status, world

LONG = "n" * 70


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def rows(core):
    return core.db.execute("SELECT node_id, sensor_id, actor, at, expires FROM attention_maintenance "
                           "ORDER BY node_id, sensor_id").fetchall()


def test_the_limits_and_the_text(core):
    assert MAINTENANCE_MINUTES == (15, 1440, 240)
    assert maintenance_text(at(0) + (T0 - T0)) == "In maintenance until 2026-03-02T12:00Z."
    assert maintenance_text(at(59)) == "In maintenance until 2026-03-02T12:00Z."  # to the minute, cut not rounded
    assert maintenance_text(at(61)) == "In maintenance until 2026-03-02T12:01Z."


def test_a_stored_time_counts_only_after_now_and_up_to_a_day_and_a_second_ahead(core):
    world(core)
    a = Attention(core)
    now = at(100)
    top = at(100 + 1440 * 60 + 1)
    for sensor, until in (("", now), ("gps", at(101)), ("cam", top), ("zzz", at(102 + 1440 * 60))):
        core.db.execute("INSERT INTO attention_maintenance VALUES ('n1', ?, 'admin', ?, ?)",
                        (sensor, format_ts(at(0)), format_ts(until)))
    assert sorted(k for k in a._maintained(now)) == [("n1", "cam"), ("n1", "gps")]
    assert [m["sensor"] for m in a.maintenance(now)] == ["cam", "gps"]  # by sensor, as the key sorts


def test_an_ended_maintenance_is_forgotten_the_next_time_the_list_is_made_and_under_the_lock(core):
    world(core)
    a = Attention(core)
    a.maintain("n1", "", 15, at(10), "admin")
    a.maintain("n1", "gps", 120, at(10), "admin")
    calls = []
    real = core.storage.begin_write
    core.storage.begin_write = lambda name: (calls.append((name, len(rows(core)))), real(name))[1]
    a._end_expired_maintenance(at(900))  # still on
    assert calls == [] and len(rows(core)) == 2
    a._end_expired_maintenance(at(10 + 15 * 60))  # exactly at its end: over
    assert calls == [("attention", 2)] and [r[1] for r in rows(core)] == ["gps"]


def test_setting_it_again_replaces_the_time_and_audits_who_and_for_how_long(core):
    world(core)
    a = Attention(core)
    a.maintain("n1", "gps", 60, at(10), "alice", at(11))
    until = a.maintain("n1", "gps", 120, at(20), "bob", at(21))
    assert until == at(20 + 7200)
    assert [(r[0], r[1], r[2], r[3], r[4]) for r in rows(core)] == [
        ("n1", "gps", "bob", format_ts(at(20)), format_ts(at(20 + 7200)))]
    log = [(at_, k, d) for at_, k, d in core.audit_log() if k.startswith("attention.maintenance")]
    assert [(k, d) for _, k, d in log] == [
        ("attention.maintenance_started", {"by": "alice", "node": "n1", "sensor": "gps", "minutes": 60}),
        ("attention.maintenance_started", {"by": "bob", "node": "n1", "sensor": "gps", "minutes": 120})]
    assert [a_ for a_, _, _ in log] == [format_ts(at(11)), format_ts(at(21))]  # stamped with the wall clock given


def test_the_row_is_stored_under_the_lock_and_before_it_is_audited(core):
    world(core)
    a = Attention(core)
    a.maintain("n1", "", 60, at(10), "alice")
    seen = []
    real_lock, real_audit = core.storage.begin_write, core.audit
    core.storage.begin_write = lambda name: (
        seen.append(("lock", name, len(rows(core)))) if name == "attention" else None, real_lock(name))[1]
    core.audit = lambda *args: (seen.append(("audit", args[1], len(rows(core)))), real_audit(*args))[1]
    a.maintain("n1", "", 90, at(20), "bob")  # replaces: the row is there before the lock, then replaced
    a.maintain("n1", "gps", 90, at(20), "bob")
    assert seen == [("lock", "attention", 1), ("audit", "attention.maintenance_started", 1),
                    ("lock", "attention", 1), ("audit", "attention.maintenance_started", 2)]
    seen.clear()
    assert a.end_maintenance("n1", "gps", at(30), "bob") is True
    assert seen == [("lock", "attention", 2), ("audit", "attention.maintenance_ended", 1)]
    seen.clear()
    assert a.end_maintenance("n1", "gps", at(31), "bob") is False
    assert seen == [("lock", "attention", 1)]  # nothing ended: nothing audited


def test_names_in_the_audit_are_cut_and_ended_maintenance_records_who_ended_it(core):
    from test_attention_maintenance import put
    put(core, LONG, "cam", "sensor.health", at(0), {"state": "ok", "error": None, "consecutive_failures": 0})
    a = Attention(core)
    a.maintain(LONG, "", 60, at(10), "alice")
    assert a.end_maintenance(LONG, "", at(20), "bob") is True
    log = [d for _, k, d in core.audit_log() if k.startswith("attention.maintenance")]
    assert log == [{"by": "alice", "node": "n" * 64, "sensor": None, "minutes": 60},
                   {"by": "bob", "node": "n" * 64, "sensor": None}]


def test_the_list_names_the_sensor_a_maintenance_is_for(core):
    world(core)
    a = Attention(core)
    a.maintain("n1", "gps", 60, at(10), "alice")
    a.maintain("n2", "", 60, at(10), "bob")
    got = [(m["node"], m["sensor"], m["by"]) for m in a.maintenance(at(20))]
    assert got == [("n1", "gps", "alice"), ("n2", None, "bob")]


def test_a_group_with_nothing_left_is_not_listed_and_held_items_are_counted_once(core):
    world(core)
    a = Attention(core)
    a.maintain("n1", "gps", 120, at(10), "admin")
    health(core, "n1", "gps", 20, "failed", "PermissionError")
    status(core, "n1", 20)
    out = report(a, 200)
    assert out["nodes"] == [] and out["status"] == "clear"
    assert [(m["sensor"], m["held"]) for m in out["maintenance"]] == [("gps", 1)]
    # a node in maintenance whose silence stands over its sensors: nothing of it is listed either
    b = Attention(core)
    b.maintain("n2", "", 120, at(210), "admin")
    out = report(b, 1500)
    assert [g["node"] for g in out["nodes"]] == ["n1"] or out["nodes"] == []
    assert causes(out) <= {("n1", None, "node_offline")}
