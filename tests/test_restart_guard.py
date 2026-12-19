"""The edge's loop guard (apps/edge/signalweave_edge/restart_guard.py): a crash loop backs off and is reported."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool
from signalweave_edge import restart_guard as rg
from signalweave_edge.restart_guard import CAP_S, FREE, RestartGuard, backoff_s
from signalweave_events import format_ts

T0 = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)


def start(path, now, *, clean=False):
    g = RestartGuard(str(path))
    wait = g.begin(now)
    g.mark_started(now + timedelta(seconds=wait))
    if clean:
        g.clean_stop()
    return g, wait


def test_the_wait_is_zero_at_first_then_doubles_to_a_cap():
    assert [backoff_s(n) for n in range(FREE)] == [0.0] * FREE
    waits = [backoff_s(n) for n in range(FREE, FREE + 8)]
    assert waits[0] == rg.BASE_S and waits[1] == 2 * rg.BASE_S and waits[-1] == CAP_S
    assert waits == sorted(waits) and max(waits) <= CAP_S


def test_a_crash_loop_backs_off_and_counts_the_earlier_starts(tmp_path):
    f, seen = tmp_path / "r", []
    for i in range(6):
        g, wait = start(f, T0 + timedelta(seconds=100 * i))
        seen.append((wait, g.recent(T0 + timedelta(seconds=100 * i + wait + 1))))
    assert [w for w, _ in seen][:FREE] == [0.0] * FREE
    assert [w for w, _ in seen][FREE] > 0 and seen[-1][1] == 5 and seen[-1][0] <= CAP_S


def test_a_clean_stop_is_not_a_crash(tmp_path):
    f = tmp_path / "r"
    for i in range(6):
        g, wait = start(f, T0 + timedelta(seconds=10 * i), clean=True)
        assert wait == 0.0 and g.recent(T0 + timedelta(seconds=10 * i)) == 0


def test_starts_are_forgiven_after_the_window(tmp_path):
    f = tmp_path / "r"
    for i in range(4):
        start(f, T0 + timedelta(seconds=i))
    later = T0 + timedelta(seconds=rg.WINDOW_S + 60)
    g, wait = start(f, later)
    assert wait == 0.0 and g.recent(later) == 0


def test_a_clock_stepped_back_fails_open(tmp_path):
    f = tmp_path / "r"
    for i in range(4):
        start(f, T0 + timedelta(hours=5, seconds=i))
    g, wait = start(f, T0)  # the clock went back five hours: those records are ahead of now
    assert wait == 0.0 and g.recent(T0) == 0
    assert len(json.loads(f.read_text())["starts"]) == 1  # and are dropped from the file


@pytest.mark.parametrize("content", ["not json", '{"starts": 3}', '{"starts": [{"at": "x"}]}',
                                     '{"starts": [{"at": "x", "clean": false}]}'])
def test_a_damaged_file_means_no_history_never_a_failure(tmp_path, content):
    f = tmp_path / "r"
    f.write_text(content)
    g, wait = start(f, T0)
    assert wait == 0.0


def test_an_unwritable_place_never_stops_the_node(tmp_path):
    g, wait = start(tmp_path / "missing" / "r", T0)
    assert wait == 0.0 and g.recent(T0) == 0
    g.clean_stop()


def test_no_path_means_no_guard():
    g = RestartGuard(None)
    assert g.begin(T0) == 0.0
    g.mark_started(T0)


def test_the_status_report_carries_the_count_and_the_wait(tmp_path):
    f = tmp_path / "r"
    for i in range(4):
        g, wait = start(f, T0 + timedelta(seconds=10 * i))
    node = EdgeNode("n", [], PrivacyFilter(PrivacyPolicy(), "n"), Spool(), MemoryTransport(), status_s=300, guard=g)
    meta = node._status_event(T0 + timedelta(seconds=45), started=True, backlog=0).metadata
    assert meta["restarts_recent"] == 3 and meta["restart_backoff_s"] == wait > 0
    plain = EdgeNode("n", [], PrivacyFilter(PrivacyPolicy(), "n"), Spool(), MemoryTransport(), status_s=300)
    assert "restarts_recent" not in plain._status_event(T0, started=True, backlog=0).metadata


def test_core_and_the_edge_agree_on_when_a_loop_starts():
    from signalweave_core.advisories import RESTART_LOOP_AT
    assert RESTART_LOOP_AT == FREE and format_ts(T0).endswith("Z")


def test_deployment_doc_states_the_first_status_limit():
    """The advisory needs a node.status, sent on the first tick: the doc must say which crashes it misses."""
    from pathlib import Path

    text = Path(__file__).resolve().parents[1].joinpath("docs/DEPLOYMENT.md").read_text()
    section = text.split("## When the edge keeps crashing", 1)[1].split("\n## ", 1)[0]
    assert "before its first status" in section
    assert "node_offline" in section
