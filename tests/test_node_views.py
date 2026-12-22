"""The 24-hour strip and the silent-node diagnostic (ADR-0024). Every event here is synthetic."""
import pytest
from signalweave_core import CoreService
from signalweave_core.nodecare import CELLS, diagnostic, timeline
from test_attention_maintenance import T0, at, health, put, status


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def cells(out, node="n1", sensor="cam"):
    return next(s for s in out["sensors"] if (s["node_id"], s["sensor_id"]) == (node, sensor))["cells"]


def reading(core, s, node="n1"):
    put(core, node, "cam", "weather.observation", at(s), {"temp_c": 1.0, "raining": False})


def test_a_state_carries_on_while_the_node_is_heard_and_silence_is_not_ok(core):
    reading(core, 0)
    health(core, "n1", "cam", 0)
    status(core, "n1", 900)
    out = timeline(core, at(3 * 900 + 60))
    assert len(cells(out)) == CELLS
    assert cells(out)[-4:] == ["ok", "ok", "silent", "silent"]
    assert cells(out)[0] == "silent"  # before anything was heard


def test_a_cell_shows_the_worst_state_in_it_and_the_next_shows_the_last(core):
    reading(core, 0)
    health(core, "n1", "cam", 10, "failed", "OSError")
    health(core, "n1", "cam", 20, "ok")
    status(core, "n1", 900)
    assert cells(timeline(core, at(960)))[-2:] == ["failed", "ok"]


def test_a_state_from_before_the_window_is_carried_in(core):
    reading(core, 0)
    health(core, "n1", "cam", 0, "degraded", "OSError")
    status(core, "n1", 100_000)
    assert cells(timeline(core, at(100_000)))[-1] == "degraded"


def test_a_sensor_that_never_reported_health_is_unknown(core):
    reading(core, 0)
    assert cells(timeline(core, at(60)))[-1] == "unknown"


def test_the_window_is_on_utc_quarter_hours_whatever_the_time(core):
    reading(core, 0)
    out = timeline(core, at(7 * 60))
    assert out["start"].startswith("2026-03-01T12:15:00") and T0.hour == 12


def codes(out):
    return [line["code"] for line in out["lines"]]


def test_the_diagnostic_says_what_core_has_and_what_it_cannot_see(core):
    put(core, "n1", "n1-supervisor", "node.status", at(0),
        {"remote_settings": False, "commands_refused": 0, "spool_backlog": 7})
    out = diagnostic(core, "n1", at(7200), at(7200))
    assert codes(out) == ["last_message", "last_status", "backlog", "pushes_off", "limit"]
    assert "2 hours ago" in out["lines"][0]["text"] and "7 events" in out["lines"][2]["text"]


def test_the_diagnostic_names_a_wrong_clock_even_with_nothing_stored(core):
    from test_node_forget import event
    core.ingest(event("n9", at(90_000), "nv-future"), at(0))
    out = diagnostic(core, "n9", at(60), at(60))
    assert codes(out) == ["never_stored", "no_status", "defer_future_timestamp", "limit"]


def test_an_unknown_node_has_no_diagnostic(core):
    with pytest.raises(KeyError):
        diagnostic(core, "nobody", at(0), at(0))


def test_the_cell_in_progress_is_not_silent_for_a_node_just_heard(core):
    reading(core, 0)
    health(core, "n1", "cam", 0)
    status(core, "n1", 1700)
    assert cells(timeline(core, at(1860)))[-1] == "ok"
    assert cells(timeline(core, at(3600)))[-1] == "silent"


def test_other_nodes_refusals_do_not_push_this_ones_out(core):
    core.ingest(b"x", at(0))
    core.audit(at(1), "reject.node_mismatch", {"source": "n1"})
    for _ in range(600):
        core.audit(at(2), "reject.node_mismatch", {"source": "other"})
    assert "reject_node_mismatch" in codes(diagnostic(core, "n1", at(60), at(60)))
