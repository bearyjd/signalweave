"""Needs attention: absence of evidence is never evidence of recovery (the principle in attention.py, "Rules").

A silence-derived item (node_offline, no_data, ingest_silent) ends only when the thing it is about reports again; core
being away, restarting or having its clock stepped never ends, holds or hides one, and until every node has reported
or had a full silence window observed since core resumed, the list says "checking", never "clear". One server-side
item stands for several nodes that went silent together. Every event here is synthetic.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_core.attention import TEXT, Attention
from signalweave_events import make_event
from signalweave_events.privacy import ATTENTION_CAUSES

T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
_n = [0]


def at(s):
    return T0 + timedelta(seconds=s)


def put(core, node, sensor, kind, received, meta):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=received, adapter="synthetic",
                   synthetic=True, event_id=f"rs-{_n[0]:08d}", metadata=meta, retention_category="long")
    assert core.ingest(json.dumps(e.to_dict()), received) == "accepted"


def heartbeat(core, node, t, sensors=("cam",), state="ok"):
    put(core, node, f"{node}-supervisor", "node.status", at(t), {"remote_settings": True, "commands_refused": 0})
    for s in sensors:
        put(core, node, s, "sensor.health", at(t), {"state": state, "error": None, "consecutive_failures": 0})


def look(core, t):
    out = Attention(core).report(at(t))
    return {(g["node"], i["sensor"], i["cause"]): i for g in out["nodes"] for i in g["issues"]}, out


def run(core, start, end, step=30, **alive):
    """The list evaluated every `step` seconds as a running core does; every result, then the last."""
    outs = [look(core, t) for t in range(start, end, step)]
    return outs, look(core, end)


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def test_the_new_causes_have_fixed_text_with_one_fix_step():
    assert "ingest_silent" in ATTENTION_CAUSES and set(TEXT) == ATTENTION_CAUSES
    severity, text, fix = TEXT["ingest_silent"]
    assert severity == "error" and "server" in text and "broker and core are running" in fix
    assert "powered" not in fix  # the node fix is the wrong step for a server-side cause


# -- T1: a gap in core while a node is already offline ---------------------------------------------------------------
def test_a_dead_node_stays_offline_through_a_gap_in_core(core):
    for t in range(0, 1001, 60):
        heartbeat(core, "n1", t)
    outs, (found, out) = run(core, 1000, 2230)
    assert ("n1", None, "node_offline") in found and out["counts"]["suppressed"] == 1  # cam's no_data is counted
    for t in range(2230 + 600, 2230 + 600 + 1500, 30):  # core did not run for 600 s, then runs every 30 s
        found, out = look(core, t)
        assert ("n1", None, "node_offline") in found and ("n1", "cam", "no_data") not in found, t
        assert out["status"] == "attention" and out["counts"]["error"] == 1 and out["counts"]["suppressed"] == 1, t


def test_a_silent_item_is_never_held_by_a_gap(core):
    for t in range(0, 1001, 60):
        heartbeat(core, "n1", t)
    run(core, 1000, 2230)
    look(core, 2230 + 5000)
    rows = core.db.execute("SELECT cause, clear_since FROM attention_issues").fetchall()
    assert rows and all(r[1] is None for r in rows), rows


# -- T2: a clock step back --------------------------------------------------------------------------------------------
def test_a_resolved_issue_ends_on_time_after_core_clock_steps_back(core):
    for t in range(0, 531, 30):
        heartbeat(core, "n1", t, state="failed")
    assert ("n1", "cam", "failed") in run(core, 0, 531)[1][0]
    heartbeat(core, "n1", 540)  # ok: the hold starts
    assert ("n1", "cam", "failed") in look(core, 541)[0]
    step = 3000  # core's clock is put back 50 minutes
    shown = []
    for t in range(570, 1300, 30):
        heartbeat(core, "n1", t - step)
        shown.append((t, ("n1", "cam", "failed") in look(core, t - step)[0]))
    # the hold is 600 s of core's own running time from 540: gone by 1200 on the old clock, not 3000 s later
    assert [t for t, on in shown if on and t > 1200] == [], shown
    assert any(on for t, on in shown if t < 1100)  # and it did hold meanwhile


def test_an_ignore_does_not_outlive_its_time_after_a_clock_step_back(core):
    for t in range(0, 301, 30):
        heartbeat(core, "n1", t, state="failed")
    found, _ = run(core, 0, 301)[1]
    iid = found[("n1", "cam", "failed")]["id"]
    Attention(core).ignore(iid, 1, at(301), "admin")  # one hour, to 3901
    step = 3000
    for t in range(331, 3961, 30):
        heartbeat(core, "n1", t - step, state="failed")
        found, _ = look(core, t - step)
    assert found[("n1", "cam", "failed")]["ignored"] is False  # old time 3961: an hour after the ignore


def test_stored_times_are_never_ahead_of_the_list_after_a_clock_step_back(core):
    for t in range(0, 301, 30):
        heartbeat(core, "n1", t, state="failed")
    run(core, 0, 301)
    look(core, 301 - 3000)
    first = core.db.execute("SELECT first_seen FROM attention_issues").fetchone()[0]
    assert first <= "2026-03-02T11:10:01Z"


# -- F1: the list after core was away ---------------------------------------------------------------------------------
def test_after_downtime_a_node_dead_for_days_is_not_all_clear(core):
    for n in ("n1", "n2"):
        heartbeat(core, n, 0)
    run(core, 0, 300)
    base = 2 * 86400
    seen = []
    for t in range(base, base + 960, 30):
        heartbeat(core, "n2", t)  # only n2 reports
        found, out = look(core, t)
        seen.append((t - base, out["status"]))
    assert all(s != "clear" for _, s in seen), seen
    assert {s for r, s in seen if r < 900} == {"checking"}
    assert seen[-1][1] == "attention"  # a full window with no word: node_offline


def test_the_checking_state_says_when_it_can_say_more_and_names_no_value_from_a_node(core):
    for n in ("n1", "n2"):
        heartbeat(core, n, 0)
    run(core, 0, 300)
    found, out = look(core, 5000)
    assert out["status"] == "checking" and out["nodes"] == []
    c = out["checking"]
    assert c["nodes"] == 2 and c["until"] == "2026-03-02T13:38:20Z"  # 5000 + 900 s after t0
    assert c["text"].count("\n") == 0 and "13:38:20" in c["text"]


def test_checking_ends_for_a_node_when_it_reports_and_when_all_have(core):
    for n in ("n1", "n2"):
        heartbeat(core, n, 0)
    run(core, 0, 300)
    assert look(core, 5000)[1]["checking"]["nodes"] == 2
    heartbeat(core, "n1", 5010)
    assert look(core, 5020)[1]["checking"]["nodes"] == 1
    heartbeat(core, "n2", 5030)
    out = look(core, 5040)[1]
    assert out["status"] == "clear" and out["checking"] is None


def test_checking_never_hides_a_listed_item(core):
    for t in range(0, 301, 30):
        heartbeat(core, "n1", t, state="failed")
        heartbeat(core, "n2", t)
    run(core, 0, 301)
    found, out = look(core, 9000)
    assert ("n1", "cam", "failed") in found and out["status"] == "attention" and out["checking"]


def test_no_checking_without_a_gap(core):
    for n in ("n1", "n2"):
        heartbeat(core, n, 0)
    found, out = run(core, 0, 300)[1]
    assert out["status"] == "clear" and out["checking"] is None


# -- F2: several nodes silent together --------------------------------------------------------------------------------
def three_nodes_then_silence(core, silent=("n1", "n2", "n3"), alive=()):
    for t in range(0, 1001, 60):
        for n in (*silent, *alive):
            heartbeat(core, n, t)
    for t in range(1060, 3000, 60):
        for n in alive:
            heartbeat(core, n, t)
        look(core, t)


def test_nodes_silenced_together_are_one_server_side_item(core):
    three_nodes_then_silence(core)
    found, out = look(core, 3000)
    assert [k for k in found if k[2] == "node_offline"] == []
    item = found[(None, None, "ingest_silent")]
    assert item["fix"] == TEXT["ingest_silent"][2] and "powered" not in item["fix"]
    assert out["counts"]["error"] == 1 and out["counts"]["suppressed"] >= 3
    assert out["nodes"][0]["node"] is None and out["nodes"][0]["suppressed"] >= 3


def test_one_silent_node_is_a_node_item_not_a_server_item(core):
    three_nodes_then_silence(core, silent=("n1",), alive=("n2", "n3"))
    found, _ = look(core, 3000)
    assert ("n1", None, "node_offline") in found and not [k for k in found if k[2] == "ingest_silent"]


def test_a_few_silent_among_many_live_nodes_are_node_items(core):
    three_nodes_then_silence(core, silent=("n1", "n2"), alive=("n3", "n4", "n5", "n6"))
    found, _ = look(core, 3000)
    assert {k for k in found if k[2] == "node_offline"} == {("n1", None, "node_offline"), ("n2", None, "node_offline")}
    assert not [k for k in found if k[2] == "ingest_silent"]


def test_nodes_that_died_at_different_times_are_node_items(core):
    for t in range(0, 6001, 60):
        heartbeat(core, "n1", min(t, 1000)) if t <= 1000 else None
        heartbeat(core, "n2", t) if t <= 4000 else None
        look(core, t)
    found, _ = look(core, 6000)
    assert {k[2] for k in found} == {"node_offline"}


def test_the_server_item_ends_when_a_node_reports_and_the_others_show_their_own(core):
    three_nodes_then_silence(core)
    assert (None, None, "ingest_silent") in look(core, 3000)[0]
    heartbeat(core, "n1", 3010)
    found, out = look(core, 3020)
    assert (None, None, "ingest_silent") in found  # in its hold: n2 and n3 are still given the benefit of the doubt
    assert not [k for k in found if k[2] == "node_offline"]
    for t in range(3050, 3000 + 700, 30):
        heartbeat(core, "n1", t)
        found, out = look(core, t)
    assert (None, None, "ingest_silent") not in found
    assert {k for k in found if k[2] == "node_offline"} == {("n2", None, "node_offline"), ("n3", None, "node_offline")}


def test_a_server_side_item_survives_a_gap_in_core(core):
    three_nodes_then_silence(core)
    for t in (3000 + 5000, 3000 + 5030, 3000 + 6000):
        found, out = look(core, t)
        assert (None, None, "ingest_silent") in found and out["status"] == "attention", t


def test_nodes_silent_together_before_a_gap_and_still_silent_after_it_are_the_server_item(core):
    """F1: the same silence is the same answer whether or not core was looking when it began (rule 5): nodes that went
    quiet within a minute of each other, and have said nothing since core resumed, are not each told to check power."""
    for n in ("n1", "n2"):
        heartbeat(core, n, 0)
    run(core, 0, 300)
    outs, (found, out) = run(core, 5000, 5000 + 960)
    assert [k for k in found if k[2] == "node_offline"] == [] and (None, None, "ingest_silent") in found
    assert out["counts"]["suppressed"] == 4 and "powered" not in found[(None, None, "ingest_silent")]["fix"]
    assert all(o[1]["status"] == "checking" for o in outs[:29])  # until the silence is observed, nothing is claimed


def test_nodes_that_were_silent_at_different_times_before_a_gap_are_node_items(core):
    heartbeat(core, "n1", 0)
    heartbeat(core, "n2", 2000)
    run(core, 0, 300)
    found, _ = run(core, 5000, 5000 + 960)[1]
    assert {k[2] for k in found} == {"node_offline"} and len(found) == 2


def test_nodes_silent_before_a_gap_that_report_after_it_are_no_item(core):
    for n in ("n1", "n2"):
        heartbeat(core, n, 0)
    run(core, 0, 300)
    for t in range(5000, 6000, 60):
        for n in ("n1", "n2"):
            heartbeat(core, n, t)
        found, out = look(core, t)
    assert not found and out["status"] == "clear"


def test_a_node_silent_since_before_a_gap_is_not_grouped_with_one_that_went_quiet_after_it(core):
    """Two arrivals are compared by their time only when both came on the same side of a gap in core."""
    for n in ("n1", "n2", "n3"):
        heartbeat(core, n, 0)
    run(core, 0, 300)
    for t in range(5000, 5300, 60):  # n3 reports after the gap, then goes quiet; n1 and n2 never do
        heartbeat(core, "n3", t)
        look(core, t)
    found, out = run(core, 5300, 5300 + 1000)[1]
    assert (None, None, "ingest_silent") in found and ("n3", None, "node_offline") in found
    assert not [k for k in found if k[0] in ("n1", "n2")] and out["counts"]["suppressed"] == 5  # n1, n2 and their cameras; n3's camera


def test_a_name_conflict_is_not_ended_by_core_being_away(core):
    for i, instance in enumerate([1, 2, 1, 2, 1]):
        put(core, "n1", "n1-supervisor", "node.status", at(i),
            {"remote_settings": True, "commands_refused": 0, "instance": instance, "boot": 1, "seq": i})
    assert ("n1", None, "node_conflict") in look(core, 10)[0]
    for t in (400_000, 400_030, 400_330):  # core away for days: the evidence has aged out, nothing said it ended
        found, out = look(core, t)
        assert ("n1", None, "node_conflict") in found and out["status"] == "attention", t
    for i in range(6):  # the node reports, now with one install number: that is the news
        put(core, "n1", "n1-supervisor", "node.status", at(400_400 + i),
            {"remote_settings": True, "commands_refused": 0, "instance": 1, "boot": 2, "seq": i})
    run(core, 400_400, 400_400 + 700)
    assert ("n1", None, "node_conflict") not in look(core, 400_400 + 701)[0]


# -- F1: the same silence is the same answer, whether or not core was looking while it began -------------------------
def test_nodes_silenced_together_are_one_server_item_even_when_core_first_looks_hours_later(core):
    """Run 1 (the list evaluated every 30 s) and run 2 (core away; the list first runs two hours later) are the same
    silence: three nodes stopped within a minute of each other. Both must name the server, not each node's power."""
    three_nodes_then_silence(core)
    first = look(core, 3000)[0]
    assert (None, None, "ingest_silent") in first
    # the same, on a core that was not evaluating: a fresh core whose list first runs 2 h after the silence began
    c2 = CoreService(profile="production")
    try:
        for t in range(0, 1001, 60):
            for n in ("n1", "n2", "n3"):
                heartbeat(c2, n, t)
        look(c2, 100)
        _, out = look(c2, 3000 + 7200)  # first look after the outage
        assert out["status"] in ("checking", "attention")
        outs = [look(c2, t)[0] for t in range(3000 + 7200 + 30, 3000 + 7200 + 1000, 30)]
        found = outs[-1]
        assert (None, None, "ingest_silent") in found and not [k for k in found if k[2] == "node_offline"], found.keys()
        assert "powered" not in found[(None, None, "ingest_silent")]["fix"]
    finally:
        c2.close()
