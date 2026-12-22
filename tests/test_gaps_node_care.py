"""Node care (ADR-0024): behaviour the mutation check (scripts/mutants_new_modules.py, targets nodecare, forget and
forget_core) found untested. Every event here is synthetic."""
import json

import pytest
from signalweave_core import CoreService
from signalweave_core.attention import Attention, StillReporting, Thresholds
from signalweave_core.nodecare import _ago, diagnostic, timeline
from test_attention_maintenance import at, causes, health, put, report, status
from test_node_forget import event, gone

LONG = "edge-" + "x" * 95  # a node id longer than the 64 characters an audit record keeps of it


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def cells(out, node="n1", sensor="cam"):
    return next(s for s in out["sensors"] if (s["node_id"], s["sensor_id"]) == (node, sensor))["cells"]


# -- the strip ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("before,after", [("ok", "disabled"), ("disabled", "degraded"), ("degraded", "failed"),
                                          ("unknown", "ok")])
def test_a_cell_shows_the_worse_of_the_state_carried_in_and_the_one_reported(core, before, after):
    if before != "unknown":
        health(core, "n1", "cam", 0, before)
    health(core, "n1", "cam", 900, after)
    assert cells(timeline(core, at(960)))[-1] == after


@pytest.mark.parametrize("ago,shown", [(600, "ok"), (660, "silent")])
def test_the_cell_in_progress_counts_a_sensor_heard_up_to_ten_minutes_ago(core, ago, shown):
    health(core, "n1", "cam", 1860 - ago)  # 12:31 now: the current cell began at 12:30
    assert cells(timeline(core, at(1860)))[-1] == shown


def test_an_event_received_exactly_at_the_start_of_the_window_is_in_it(core):
    health(core, "n1", "cam", 900, "failed")  # the window ending in the cell of at(86400) starts at at(900)
    out = timeline(core, at(86400))
    assert out["start"] == "2026-03-02T12:15:00Z" and cells(out)[0] == "failed"


def test_the_strips_are_in_node_then_sensor_order(core):
    for node, sensor in (("n2", "b"), ("n1", "b"), ("n2", "a"), ("n1", "a")):
        health(core, node, sensor, 0)
    order = [(s["node_id"], s["sensor_id"]) for s in timeline(core, at(60))["sensors"]]
    assert order == [("n1", "a"), ("n1", "b"), ("n2", "a"), ("n2", "b")]


# -- the diagnostic ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("seconds,said", [(-60, "at a time ahead of core's clock"), (0, "0 minutes ago"),
                                          (59, "0 minutes ago"), (60, "1 minute ago"), (120, "2 minutes ago"),
                                          (119 * 60, "119 minutes ago"), (120 * 60, "2 hours ago"),
                                          (2879 * 60, "47 hours ago"), (2880 * 60, "2 days ago"),
                                          (3 * 1440 * 60 - 60, "2 days ago")])
def test_how_long_ago_is_said(seconds, said):
    assert _ago(at(seconds), at(0)) == said


def test_the_diagnostic_quotes_the_times_as_stored_and_looks_back_one_day(core):
    status(core, "n1", 0)
    core.ingest(event("n1", at(200_000), "gap-late-1"), at(3600))  # put off: its clock is far ahead
    lines = {line["code"]: line["text"] for line in diagnostic(core, "n1", at(3600 + 23 * 3600), at(0))["lines"]}
    assert lines["last_message"] == "Last message stored from this node: 2026-03-02T12:00:00Z, 24 hours ago."
    assert lines["defer_future_timestamp"].endswith("Latest record: 2026-03-02T13:00:00Z.")
    later = diagnostic(core, "n1", at(3600 + 25 * 3600), at(0))["lines"]
    assert "defer_future_timestamp" not in [line["code"] for line in later]


def test_the_diagnostic_names_restarts_and_a_second_install(core):
    for i in range(6):
        put(core, "n1", "n1-supervisor", "node.status", at(i * 60),
            {"remote_settings": True, "commands_refused": 0, "instance": 1 + i % 2, "restarts_recent": 4})
    codes = {line["code"]: line["text"] for line in diagnostic(core, "n1", at(400), at(400))["lines"]}
    assert codes["restarts"] == "At that report it had restarted 4 times in a short while."
    assert codes["conflict"] == "Two installs seem to be using this node id."


# -- forget and restore ------------------------------------------------------------------------------------------
def test_a_node_last_heard_exactly_the_silence_window_ago_is_still_reporting(core):
    att = gone(core)  # n2 was last heard at 0; the window is 900 s
    with pytest.raises(StillReporting):
        att.forget("n2", at(900), "admin")
    att.forget("n2", at(901), "admin")


def test_forgetting_twice_keeps_one_row_and_restoring_twice_records_once(core):
    att = gone(core)
    att.forget("n2", at(3600), "admin")
    att.forget("n2", at(3700), "admin")
    assert core.db.execute("SELECT COUNT(*) FROM attention_forgotten").fetchone()[0] == 1
    assert att.restore("n2", at(3800), "admin") is True and att.restore("n2", at(3900), "admin") is False
    kinds = [k for (k,) in core.db.execute("SELECT kind FROM audit WHERE kind LIKE 'node.%' ORDER BY id")]
    assert kinds == ["node.forgotten", "node.forgotten", "node.restored"]


def test_a_server_item_drops_a_forgotten_node_and_ends_with_the_last(core):
    for n in ("n1", "n2", "n3"):
        status(core, n, 0)
    status(core, "n4", 0)
    att = Attention(core)
    for s in range(0, 3601, 300):
        status(core, "n4", s)
        out = report(att, s)
    (iid,) = [i["id"] for g in out["nodes"] for i in g["issues"] if i["cause"] == "ingest_silent"]
    marks = att._witnesses()[iid]["marks"]
    att.forget("n2", at(3600), "admin")
    kept = att._witnesses()[iid]
    assert kept["nodes"] == ["n1", "n3"] and set(kept["marks"]) == {"n1", "n3"} and kept["marks"]["n1"] == marks["n1"]
    att.forget("n1", at(3600), "admin")
    att.forget("n3", at(3600), "admin")
    assert iid not in att._witnesses()
    assert not core.db.execute("SELECT 1 FROM attention_issues WHERE issue_id=?", (iid,)).fetchone()


def test_a_long_node_id_is_matched_as_the_audit_records_keep_it(core):
    status(core, "n1", 0)
    status(core, LONG, 0)
    core.ingest(event(LONG, at(200_000), "gap-long-1"), at(100))
    assert set(core.turned_away_since(LONG, at(0))) == {"defer.future_timestamp"}
    att = Attention(core)
    for s in range(300, 1201, 300):
        status(core, "n1", s)
        report(att, s)
    att.forget(LONG, at(1200), "admin")
    att.restore(LONG, at(1300), "admin")
    att.forget(LONG, at(1400), "admin")
    status(core, LONG, 1500)  # it speaks: listed again
    names = [json.loads(d)["node"] for (d,) in core.db.execute(
        "SELECT detail FROM audit WHERE kind IN ('node.forgotten', 'node.restored', 'node.returned') ORDER BY id")]
    assert names == [LONG[:64]] * 4


def test_a_forgotten_long_named_nodes_wrong_clock_does_not_count_toward_the_servers(core):
    status(core, "n1", 0)
    for node in (LONG, "n3"):
        status(core, node, 0)
        core.ingest(event(node, at(100_000), f"gap-clock-{node[:8]}"), at(100))
    att = Attention(core, Thresholds(clock_window_s=3600))
    for s in range(300, 901, 300):
        status(core, "n1", s)
        out = report(att, s)
    assert (None, None, "server_clock") in causes(out)
    att.forget(LONG, at(1200), "admin")
    for s in range(1200, 2101, 300):
        status(core, "n1", s)
        out = report(att, s)
    assert (None, None, "server_clock") not in causes(out)


# -- locks -------------------------------------------------------------------------------------------------------
def spy(core, monkeypatch):
    """What forget, restore and ingest do, in order: each lock taken and each audit record written."""
    seen: list[tuple[str, str]] = []
    real_lock, real_row = core.storage.begin_write, core._audit_row
    monkeypatch.setattr(core.storage, "begin_write", lambda lock: (seen.append(("lock", lock)), real_lock(lock))[1])
    monkeypatch.setattr(core, "_audit_row", lambda now, kind, detail: (seen.append(("row", kind)),
                                                                       real_row(now, kind, detail))[1])
    return seen


def test_forget_and_restore_write_their_audit_record_under_both_locks(core, monkeypatch):
    att = gone(core)
    seen = spy(core, monkeypatch)
    att.forget("n2", at(3600), "admin")
    assert seen == [("lock", "attention"), ("lock", "audit"), ("row", "node.forgotten")]
    seen.clear()
    att.restore("n2", at(3700), "admin")
    assert seen == [("lock", "attention"), ("lock", "audit"), ("row", "node.restored")]


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_a_report_takes_the_attention_lock_only_where_a_forget_can_be_unseen(core, monkeypatch, backend):
    att = gone(core)
    status(core, "n1", 3600)
    seen = spy(core, monkeypatch)
    monkeypatch.setattr(core.storage, "name", backend)
    status(core, "n1", 3700)  # never forgotten
    assert ("lock", "attention") not in seen or backend == "postgres"
    att.forget("n2", at(3800), "admin")
    real = core._heard_again

    def only_after_insert(node, now, *, settle=False):  # the first looks miss the row: a forget not yet committed
        if settle:
            real(node, now, settle=True)
    monkeypatch.setattr(core, "_heard_again", only_after_insert)
    seen.clear()
    status(core, "n2", 3900)
    if backend == "sqlite":  # one writer at a time: the forget saw the insert or has committed
        assert ("lock", "attention") not in seen
    else:  # the forget's row may not be visible yet: wait for its lock, then look
        assert seen.index(("lock", "attention")) < seen.index(("lock", "audit"))
    assert seen[-1] == ("row", "node.returned") and core.forgotten_nodes() == set()


def test_a_report_from_a_node_never_forgotten_writes_nothing_more(core, monkeypatch):
    gone(core)
    seen = spy(core, monkeypatch)
    status(core, "n1", 3700)
    assert ("row", "node.returned") not in seen
