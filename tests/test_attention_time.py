"""The needs-attention list under node clocks that step: order is arrival at core, durations are core's receipt clock.
Every event here is synthetic (provenance.synthetic = true)."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_core.attention import ONLY_NODE_CLOCK_FIX, ONLY_NODE_FIX, PUSH_FIX, TEXT, Attention, reference
from signalweave_events import make_event

T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
_n = [0]


def at(s):
    return T0 + timedelta(seconds=s)


def put(core, node, sensor, kind, ts, received, meta):
    """An event the node stamped `ts` that core received at `received` (the two clocks need not agree)."""
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=ts, adapter="synthetic", synthetic=True,
                   event_id=f"tm-{_n[0]:08d}", metadata=meta, retention_category="long")
    return core.ingest(json.dumps(e.to_dict()), received)


def health(core, node, sensor, ts, received, state="ok"):
    put(core, node, sensor, "sensor.health", ts, received, {"state": state, "error": None, "consecutive_failures": 0})


def status(core, node, ts, received):
    put(core, node, f"{node}-supervisor", "node.status", ts, received, {"remote_settings": True, "commands_refused": 0})


def shown(core, now):
    out = Attention(core).report(now)
    return {(i["cause"], i["sensor"]): i for g in out["nodes"] for i in g["issues"]}, out


def run(core, start, end, step=30):
    """The list evaluated every 30 s as a running core does; the result of the last one (at `end`)."""
    for t in range(start, end, step):
        shown(core, at(t))
    return shown(core, at(end))


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def test_a_node_clock_stepping_back_does_not_hide_a_failing_sensor(core):
    status(core, "n1", at(1000), at(1000))
    health(core, "n1", "cam", at(1000), at(1000), "ok")
    for k in range(6):  # the node's clock stepped back 500 s: its stamps are older than the ok report's
        status(core, "n1", at(1000 + 60 * k - 500), at(1000 + 60 * k))
        health(core, "n1", "cam", at(1000 + 60 * k - 500), at(1000 + 60 * k), "failed")
    found, out = shown(core, at(1330))
    assert ("failed", "cam") in found and out["status"] == "attention"


def test_the_same_step_when_core_stamps_arrival_with_the_stamp(core):
    """The probe as first reported: ok at 1000, then failed at 600..840 (receipt = stamp: core's clock is back too)."""
    status(core, "n1", at(1000), at(1000))
    health(core, "n1", "cam", at(1000), at(1000), "ok")
    for s in range(600, 841, 60):
        status(core, "n1", at(s), at(s))
        health(core, "n1", "cam", at(s), at(s), "failed")
    found, out = shown(core, at(840))
    assert ("failed", "cam") in found and out["status"] == "attention"


def test_a_recovered_sensor_is_not_kept_failed_by_a_stale_stamp(core):
    status(core, "n1", at(5000), at(5000))
    for k in range(4):
        health(core, "n1", "cam", at(5000 + 30 * k), at(5000 + 30 * k), "failed")
    assert ("failed", "cam") in shown(core, at(5120))[0]
    health(core, "n1", "cam", at(2000), at(5150), "ok")  # recovered, stamped by a clock that is 50 min behind
    status(core, "n1", at(2000), at(5150))
    run(core, 5160, 5160 + 700)  # the item enters its hold, and core runs through it (time not run does not count)
    status(core, "n1", at(2000 + 700), at(5160 + 700))
    health(core, "n1", "cam", at(2000 + 700), at(5160 + 700), "ok")
    found, out = shown(core, at(5160 + 701))
    assert found == {} and out["status"] == "clear"


def test_a_live_node_with_a_clock_far_behind_is_not_offline(core):
    for k in range(10):  # every report stamped 50 minutes in the past, received on time
        status(core, "n1", at(60 * k - 3000), at(60 * k))
        health(core, "n1", "cam", at(60 * k - 3000), at(60 * k), "ok")
    found, out = shown(core, at(600))
    assert found == {} and out["status"] == "clear"


def defer(core, t):
    assert put(core, "n1", "cam", "sensor.health", at(t) + timedelta(days=1), at(t),
               {"state": "ok", "error": None, "consecutive_failures": 0}) == "deferred"


def clock_node(core, until=60):
    """n1 reports fine until t=0, then its clock jumps a day ahead: core defers (and so does not store) every event,
    one every 30 s up to `until`."""
    status(core, "n1", at(0), at(0))
    health(core, "n1", "cam", at(0), at(0), "ok")
    health(core, "n1", "gps", at(0), at(0), "ok")
    for t in range(30, until + 1, 30):
        defer(core, t)


@pytest.mark.parametrize("t,suppressed", [(60, 0), (1200, 2), (3000, 2)])
def test_a_node_whose_clock_is_far_ahead_stays_a_clock_problem_not_offline(core, t, suppressed):
    clock_node(core, until=t)
    found, out = shown(core, at(t))
    assert ("clock_suspect", None) in found and ("node_offline", None) not in found
    # the only node there is: its clock may be right and core's behind, so the step names the server too
    assert found[("clock_suspect", None)]["fix"] == ONLY_NODE_CLOCK_FIX
    assert TEXT["clock_suspect"][2] in ONLY_NODE_CLOCK_FIX and "check the date and time" in ONLY_NODE_CLOCK_FIX
    assert out["counts"]["suppressed"] == suppressed and len(out["nodes"]) == 1
    assert [i["cause"] for i in out["nodes"][0]["issues"]] == ["clock_suspect"]


def test_the_clock_problem_gives_way_to_offline_when_the_node_goes_quiet_for_good(core):
    clock_node(core)
    found, out = run(core, 60, 60 + 7300)  # the last deferred event is over the clock window old
    assert ("node_offline", None) in found and found[("node_offline", None)]["fix"] == ONLY_NODE_FIX
    assert [i["cause"] for i in out["nodes"][0]["issues"]] == ["node_offline"]  # the clock item is in its hold
    assert not run(core, 60 + 7300, 60 + 7300 + 601)[0].keys() - {("node_offline", None)}


def test_a_node_that_was_never_stored_but_is_deferred_is_still_listed(core):
    assert put(core, "n9", "cam", "sensor.health", at(0) + timedelta(days=2), at(0),
               {"state": "ok", "error": None, "consecutive_failures": 0}) == "deferred"
    found, out = shown(core, at(10))
    assert ("clock_suspect", None) in found and out["status"] == "attention" and out["nodes_seen"] == 1


# -- review fixes: a node clock at 1970, a core gap, a core clock that was ahead, the fix step of a refusal ------
def test_retention_does_not_make_a_live_failing_node_vanish_when_its_stamps_are_in_1970(core):
    """A node that booted with no RTC stamps 1970, and core receives it now: retention counts from receipt."""
    old = datetime(1970, 1, 2, tzinfo=timezone.utc)
    for k in range(10):
        status(core, "n1", old + timedelta(seconds=60 * k), at(60 * k))
        health(core, "n1", "cam", old + timedelta(seconds=60 * k), at(60 * k), "degraded")
    assert ("degraded", "cam") not in run(core, 0, 250)[0]  # not yet: it needs 300 s
    assert core.apply_retention(at(250)) == 0
    found, out = run(core, 250, 700)
    assert ("degraded", "cam") in found and out["status"] == "attention" and out["nodes_seen"] == 1
    assert ("node_offline", None) in run(core, 700, 540 + 1000)[0]  # and when it goes quiet it is reported as such


def test_retention_still_removes_old_operational_events_by_their_receipt(core):
    status(core, "n1", at(0), at(0))
    health(core, "n1", "cam", at(0), at(0), "ok")
    assert core.apply_retention(at(0) + timedelta(days=800)) == 2


def two_nodes_reporting(core, until=1140):
    for k in range(0, until // 60 + 1):
        for n in ("n1", "n2"):
            status(core, n, at(60 * k), at(60 * k))
            if k % 5 == 0:
                health(core, n, "cam", at(60 * k), at(60 * k), "ok")


def test_a_core_clock_step_forward_does_not_invent_offline_nodes_or_quiet_sensors(core):
    two_nodes_reporting(core)
    assert shown(core, at(1180))[1]["status"] == "clear"
    found, out = shown(core, at(1180 + 3000))  # core's own clock jumped 50 minutes (NTP after boot, a long suspend)
    assert found == {} and out["status"] == "checking"  # nothing invented, and nothing claimed about the nodes either
    for n in ("n1", "n2"):
        status(core, n, at(4200), at(4200))
        health(core, n, "cam", at(4200), at(4200), "ok")
    found, out = shown(core, at(4230))
    assert found == {} and out["status"] == "clear"
    assert core.db.execute("SELECT COUNT(*) FROM attention_issues").fetchone()[0] == 0


def test_a_node_that_stays_silent_after_a_core_gap_is_reported_once_the_usual_time_has_passed(core):
    two_nodes_reporting(core)
    shown(core, at(1180))
    shown(core, at(4180))  # the gap: silence is measured from here
    assert run(core, 4180, 4180 + 890)[1]["status"] == "checking"
    found, out = run(core, 4180 + 890, 4180 + 901)
    # both went quiet within a minute of each other, before the gap: the server item (rule 5), not two items on power
    assert ("ingest_silent", None) in found and not [k for k in found if k[0] == "node_offline"]
    assert out["counts"]["error"] == 1


def test_a_silent_node_is_reported_when_the_list_is_evaluated_as_often_as_core_does(core):
    two_nodes_reporting(core)
    t = 1180
    while t <= 2100:
        found, out = shown(core, at(t))
        t += 30
    # two nodes silent together are one server-side item, with both nodes and their sensors counted under it (rule 5)
    assert out["counts"]["error"] == 1 and ("ingest_silent", None) in found and out["counts"]["suppressed"] == 4


def test_a_core_restart_after_downtime_does_not_invent_offline_nodes(tmp_path):
    path = str(tmp_path / "core.db")
    c = CoreService(path, profile="production")
    two_nodes_reporting(c)
    assert shown(c, at(1180))[1]["status"] == "clear"
    c.close()
    c = CoreService(path, profile="production")  # down for 2 hours
    try:
        assert shown(c, at(1180 + 7200))[1]["status"] == "checking"
    finally:
        c.close()


def test_a_core_clock_that_was_ahead_and_is_corrected_does_not_hide_a_dead_node(core):
    """Core stored a report at wall + 3 h; the clock is then put right and the node says nothing more."""
    status(core, "n1", at(3 * 3600), at(3 * 3600))
    health(core, "n1", "cam", at(3 * 3600), at(3 * 3600), "ok")
    assert reference(core, at(0)) == at(0)  # a production core's list is never moved by a receipt in the future
    assert shown(core, at(0))[1]["status"] == "checking"
    found, out = run(core, 0, 3600)
    assert ("node_offline", None) in found and out["status"] == "attention"
    assert run(core, 3600, 3600 + 3 * 3600)[1]["counts"]["error"] == 1


def test_a_lab_core_with_simulated_receipts_keeps_the_simulated_clock(tmp_path):
    c = CoreService(str(tmp_path / "lab.db"), profile="lab")
    try:
        future = datetime.now(timezone.utc) + timedelta(days=180)
        status(c, "n1", future, future)
        assert reference(c, datetime.now(timezone.utc)) == future
    finally:
        c.close()


@pytest.mark.parametrize("reason,words", [("invalid_setting", "supports"), ("unsupported", "supports"),
                                          ("expired", "clock"), ("failed", "log"), ("no_key", "key")])
def test_the_fix_for_a_refused_change_follows_the_reason(core, reason, words):
    healthy_node(core)
    seq = core.queue_command("n1", {"adapters": {"cam": {"enabled": False}}}, at(0), "admin")
    core.fail_command("n1", seq, reason, at(6))
    found, _ = shown(core, at(10))
    fix = found[("push_refused", None)]["fix"]
    assert words in fix and "remote settings" not in fix and fix.endswith(".")
    assert reason not in fix


def test_a_change_that_ran_out_of_time_with_pushes_off_points_at_remote_settings(core):
    healthy_node(core)
    seq = core.queue_command("n1", {"adapters": {"cam": {"enabled": False}}}, at(0), "admin")
    core.db.execute("UPDATE node_commands SET state='expired' WHERE seq=?", (seq,))
    core.db.commit()
    put(core, "n1", "n1-supervisor", "node.status", at(8), at(8), {"remote_settings": False, "commands_refused": 0})
    assert "remote settings" in shown(core, at(10))[0][("push_refused", None)]["fix"]


def test_every_reason_a_node_or_core_gives_has_its_own_fix_step():
    from signalweave_events.privacy import EVENT_TYPES
    reasons = set(EVENT_TYPES["node.command"]["reason"]) | {"no_key"}
    assert reasons <= set(PUSH_FIX)


def healthy_node(core):
    status(core, "n1", at(0), at(0))
    health(core, "n1", "cam", at(0), at(0), "ok")


def sensor_health_ok():
    return {"state": "ok", "error": None, "consecutive_failures": 0}


def test_a_stale_bad_report_after_a_gap_in_core_is_not_raised_at_once(core):
    """A degraded report 10 s before core went away for 40 min: the first list after the gap must not count the gap
    as time the sensor was bad (it needs 5 minutes of it), and the ok report that was queued clears it."""
    status(core, "n1", at(0), at(0))
    health(core, "n1", "cam", at(0), at(0), "ok")
    run(core, 0, 90)
    health(core, "n1", "cam", at(100), at(100), "degraded")
    status(core, "n1", at(100), at(100))
    assert shown(core, at(110))[0] == {}
    found, out = shown(core, at(2400))  # core restarted; the ok report is not in yet
    assert found == {} and out["status"] == "checking"
    health(core, "n1", "cam", at(2410), at(2410), "ok")
    status(core, "n1", at(2410), at(2410))
    assert shown(core, at(2420))[0] == {}
    # a sensor that stays bad after the gap is raised once it has been bad for the debounce, counted from the gap
    health(core, "n1", "cam", at(2430), at(2430), "degraded")
    assert shown(core, at(2440))[0] == {}
    found, _ = run(core, 2440, 2430 + 301)
    assert ("degraded", "cam") in found


def test_a_core_clock_step_forward_does_not_raise_a_sensor_that_was_bad_for_seconds(core):
    status(core, "n1", at(0), at(0))
    health(core, "n1", "cam", at(0), at(0), "ok")
    health(core, "n1", "cam", at(100), at(100), "degraded")
    status(core, "n1", at(100), at(100))
    assert shown(core, at(110))[0] == {}
    found, _ = shown(core, at(110 + 3000))
    assert ("degraded", "cam") not in found


def test_a_backlog_report_from_before_a_gap_in_core_is_not_raised_at_once(core):
    put(core, "n1", "n1-supervisor", "node.status", at(0), at(0),
        {"remote_settings": True, "commands_refused": 0, "spool_backlog": 500})
    shown(core, at(10))
    found, _ = shown(core, at(1200))  # core was away; the drained report is not in yet
    assert ("delivery_backlog", None) not in found


def test_a_node_that_has_fixed_its_clock_is_not_a_clock_problem(core):
    status(core, "n1", at(0), at(0))
    health(core, "n1", "cam", at(0), at(0), "ok")
    for t in range(30, 600, 30):
        defer(core, t)
    assert ("clock_suspect", None) in run(core, 600, 630)[0]
    for t in range(660, 1500, 30):  # the clock is put right: the node reports normally again
        status(core, "n1", at(t), at(t))
        health(core, "n1", "cam", at(t), at(t), "ok")
        shown(core, at(t))
    assert ("clock_suspect", None) not in shown(core, at(1500))[0]


def test_a_node_that_lost_power_is_offline_not_a_clock_problem_a_few_minutes_after_its_last_deferral(core):
    clock_node(core, until=600)  # deferring every 30 s, then silent: the cord was pulled
    found, out = run(core, 600, 600 + 1100)
    assert ("node_offline", None) in found and ("clock_suspect", None) not in found
    assert found[("node_offline", None)]["fix"] == ONLY_NODE_FIX


def test_the_fix_for_an_expired_change_with_pushes_off_is_not_an_older_refusals(core):
    healthy_node(core)
    cmd = {"adapters": {"cam": {"enabled": False}}}
    first = core.queue_command("n1", cmd, at(0), "admin")
    core.fail_command("n1", first, "invalid_setting", at(6))
    second = core.queue_command("n1", cmd, at(20), "admin")
    core.db.execute("UPDATE node_commands SET state='expired' WHERE seq=?", (second,))
    core.db.commit()
    put(core, "n1", "n1-supervisor", "node.status", at(30), at(30), {"remote_settings": False, "commands_refused": 0})
    fix = shown(core, at(40))[0][("push_refused", None)]["fix"]
    assert "remote settings" in fix and "supports" not in fix


# -- a step back of core's own clock moves every time the list reads, not only the ones it stored itself ------------
@pytest.mark.parametrize("quiet", [0, 600, 1200, 1800, 2400, 3000])
def test_a_clock_item_does_not_outlive_a_step_back_of_core_clock_when_the_node_loses_power(core, quiet):
    """The deferral records are core's receipt clock too. n1 is deferred until t=1470, core's clock steps back 3000 s,
    and n1 sends nothing more (power lost): within the clock window of the step it is offline, not a clock problem."""
    clock_node(core, until=1470)
    run(core, 1470, 1500)
    back = 3000
    found, _ = run(core, 1500 - back, 1500 - back + quiet)  # the list runs on the stepped clock every 30 s
    if quiet < 900:
        assert ("clock_suspect", None) in found
    else:
        assert ("node_offline", None) in found and ("clock_suspect", None) not in found, quiet
        assert found[("node_offline", None)]["fix"] == ONLY_NODE_FIX


def test_a_step_back_of_core_clock_keeps_the_time_a_refused_command_has_left(core):
    """`issued` of the newest refused command is a time of the old clock too: not 24 h plus the step."""
    status(core, "n1", at(0), at(0))
    seq = core.queue_command("n1", {"adapters": {"cam": {"enabled": False}}}, at(0), "admin")
    core.fail_command("n1", seq, "invalid_setting", at(6))

    def alive(start, end):  # n1 reports every 5 minutes, the list runs every 30 s
        for t in range(start, end, 30):
            if t % 300 == 0:
                status(core, "n1", at(t), at(t))
            shown(core, at(t))
        return shown(core, at(end))[0]

    assert ("push_refused", None) in alive(0, 86400 - 600)
    back = 50000
    assert ("push_refused", None) in alive(86400 - 600 - back, 86400 - 300 - back)  # 5 of the 10 minutes left
    assert ("push_refused", None) not in alive(86400 - 300 - back, 86400 + 600 - back)  # 24 h are over


def test_an_unobserved_record_ahead_of_core_clock_is_not_taken_for_a_fresh_one_forever(core):
    """The list did not run before the step, so the record cannot be moved with it: it counts from when it is seen,
    and ends a clock window later (it is not clamped to 'just now' for as long as the step is long)."""
    clock_node(core, until=1470)
    found, _ = run(core, 1500 - 3000, 1500 - 3000 + 1000)
    assert ("node_offline", None) in found and ("clock_suspect", None) not in found


def test_a_clock_problem_with_two_nodes_known_keeps_the_plain_step(core):
    clock_node(core)
    status(core, "n2", at(0), at(0))
    health(core, "n2", "cam", at(0), at(0), "ok")
    found, _ = shown(core, at(60))
    assert found[("clock_suspect", None)]["fix"] == TEXT["clock_suspect"][2]
