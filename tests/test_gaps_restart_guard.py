"""Tests that kill the mutants of restart_guard.py that the first tests let live (scripts/mutants_new_modules.py)."""
import json
import logging
from datetime import datetime, timedelta, timezone

from signalweave_edge import restart_guard as rg
from signalweave_edge.restart_guard import RestartGuard, backoff_s
from signalweave_events import format_ts

T0 = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)


def seed(path, records):
    path.write_text(json.dumps({"starts": [{"at": format_ts(t), "clean": c} for t, c in records]}))


def test_the_limits_are_the_documented_ones():
    assert (rg.WINDOW_S, rg.CAP_S, rg.KEEP, rg.BASE_S, rg.FREE) == (1800.0, 300.0, 20, 10.0, 2)
    assert backoff_s(2) == 10.0 and backoff_s(3) == 20.0 and backoff_s(5) == 80.0
    assert backoff_s(1000) == 300.0  # the cap holds for any number of starts (and the exponent does not overflow)
    g = RestartGuard(None)
    assert g.prior == 0 and g.backoff_s == 0.0


def test_a_start_exactly_at_the_window_still_counts_and_one_second_older_does_not(tmp_path):
    f = tmp_path / "r"
    seed(f, [(T0 - timedelta(seconds=rg.WINDOW_S), False)] * 2)
    g = RestartGuard(str(f))
    assert g.begin(T0) == backoff_s(2) > 0 and g.prior == 2
    seed(f, [(T0 - timedelta(seconds=rg.WINDOW_S + 1), False)] * 2)
    assert RestartGuard(str(f)).begin(T0) == 0.0


def test_a_start_stamped_exactly_now_counts_and_is_kept(tmp_path):
    f = tmp_path / "r"
    seed(f, [(T0, False)] * 2)
    g = RestartGuard(str(f))
    assert g.begin(T0) > 0
    g.mark_started(T0)
    assert len(json.loads(f.read_text())["starts"]) == 3


def test_only_the_newest_twenty_records_are_kept(tmp_path):
    f = tmp_path / "r"
    seed(f, [(T0 - timedelta(seconds=100 - i), True) for i in range(30)])
    g = RestartGuard(str(f))
    g.begin(T0)
    assert len(g._records) == rg.KEEP
    g.mark_started(T0)
    assert len(json.loads(f.read_text())["starts"]) == rg.KEEP


def test_a_record_that_is_not_a_time_is_dropped_and_the_rest_counts(tmp_path):
    f = tmp_path / "r"
    f.write_text(json.dumps({"starts": [{"at": "garbage", "clean": False},
                                        {"at": format_ts(T0 - timedelta(seconds=5)), "clean": False},
                                        {"at": format_ts(T0 - timedelta(seconds=6)), "clean": False}]}))
    g = RestartGuard(str(f))
    assert g.begin(T0) == backoff_s(2)
    assert len(g._records) == 2


def test_a_missing_or_unset_file_is_silent_and_a_damaged_one_warns_once(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="signalweave.edge"):
        RestartGuard(None).begin(T0)
        RestartGuard(str(tmp_path / "none")).begin(T0)
        assert not caplog.records
        bad = tmp_path / "bad"
        bad.write_text("not json")
        g = RestartGuard(str(bad))
        g.begin(T0)
        g.begin(T0)
        assert [r.getMessage() for r in caplog.records] == [
            "the restart history cannot be read: no back-off for a crash loop"]


def test_an_unwritable_place_warns_once_and_a_bare_file_name_works(tmp_path, caplog, monkeypatch):
    with caplog.at_level(logging.WARNING, logger="signalweave.edge"):
        g = RestartGuard(str(tmp_path / "missing" / "r"))
        g.begin(T0)
        g.mark_started(T0)
        g.clean_stop()
    assert [r.getMessage() for r in caplog.records] == [
        "the restart history cannot be written: no back-off for a crash loop"]
    monkeypatch.chdir(tmp_path)  # a path with no directory part is written beside the working directory
    h = RestartGuard("r")
    h.begin(T0)
    h.mark_started(T0)
    assert json.loads((tmp_path / "r").read_text())["starts"][0]["clean"] is False
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".restarts-")]  # no temporary file is left


def test_the_file_never_holds_a_half_written_history(tmp_path):
    f = tmp_path / "r"
    g = RestartGuard(str(f))
    g.begin(T0)
    g.mark_started(T0)
    assert [r["clean"] for r in json.loads(f.read_text())["starts"]] == [False]
    g.clean_stop()
    assert [r["clean"] for r in json.loads(f.read_text())["starts"]] == [True]


def test_a_full_disk_leaves_no_file_behind_although_a_run_writes_every_few_minutes(tmp_path, monkeypatch):
    g = RestartGuard(str(tmp_path / "r"))
    g.mark_started(T0)

    def full(*_a, **_k):
        raise OSError(28, "full")
    monkeypatch.setattr("signalweave_edge.restart_guard.json.dump", full)
    g.alive(T0 + timedelta(minutes=5))
    assert [p.name for p in tmp_path.iterdir()] == ["r"]
