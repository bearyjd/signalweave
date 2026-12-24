"""Tests that kill the mutants of accuracy.py and countcheck.py that the first tests let live
(scripts/mutants_new_modules.py)."""
import json

import pytest
from coverage_site import WIDER, H, M, Site, at
from signalweave_analytics import accuracy
from signalweave_analytics.accuracy import of_hundred
from signalweave_core import CoreService, countcheck
from signalweave_core.countcheck import CountChecks
from signalweave_events import format_ts
from test_countcheck import SHOWN, START, WALK, S, begun, person, report, row, said, settled, tally

END = START + 20 * M


@pytest.fixture
def site():
    s = Site()
    s.running(5, "Walkway", "Drive")
    yield s
    s.core.close()


def test_the_numbers():
    assert (accuracy.RULE_VERSION, countcheck.MAX_OPEN, countcheck.MAX_RESULTS) == (1, 16, 200)


def test_a_range_never_leaves_0_to_100():
    assert {of_hundred(n, n)[1] for n in range(10, 501)} == {100}
    assert {of_hundred(0, n)[0] for n in range(10, 501)} == {0}
    assert all(0 <= accuracy.wilson(0, n)[0] and accuracy.wilson(n, n)[1] <= 1 for n in range(1, 501))


def test_a_time_since_the_start_has_a_limit(site):
    checks, check = begun(site)
    assert not checks.contact(check, {"elapsed_ms": 10**9}, START, "ann")["taken"]
    with pytest.raises(ValueError):
        checks.contact(check, {"elapsed_ms": 10**9 + 1}, START, "ann")


def test_a_forgotten_node_without_a_check_writes_nothing(site):
    assert countcheck.node_forgotten(site.core, "n1") is False
    assert site.core.db.execute("SELECT 1 FROM settings WHERE key='countchecks'").fetchone() is None


def test_every_change_holds_the_lock_of_the_deletions(site, monkeypatch):
    held, real = [], site.core.storage.begin_write
    monkeypatch.setattr(site.core.storage, "begin_write", lambda name: (held.append(name), real(name))[1])
    checks, check = begun(site)
    checks.contact(check, said(1), START + S, "ann")
    checks.stop(check, said(2), START + 2 * S, "ann")
    checks.delete(check, START + 3 * S, "ann")
    assert held == ["audit"] * 4


def test_long_names_are_cut_in_the_audit_log(site):
    CountChecks(site.core).start("n" * 70, "s" * 70, "Walkway", "person", START, "ann")
    assert [d for _, k, d in site.core.audit_log() if k == "countcheck.started"] == \
        [{"by": "ann", "node": "n" * 64, "sensor": "s" * 64}]


@pytest.mark.sqlite_only(reason="reads the files of SQLite")
def test_taps_that_are_too_old_leave_the_journal_too(tmp_path):
    site = Site(CoreService(str(tmp_path / "core.db"), node_rate=0))
    site.running(5, "Walkway")
    tally(site, [654.321])
    CountChecks(site.core).tidy(START + 23 * H)
    assert not any(b"654321" in p.read_bytes() for p in tmp_path.iterdir())
    site.core.close()


def test_a_check_that_went_meanwhile_is_left_alone(site):
    checks, check = begun(site)
    stored = json.loads(row(site))
    assert checks._settle([], check, START + H) is False
    assert checks._settle(stored, check, START + S) is False and "taps" in stored[0]


def test_a_count_exactly_five_seconds_before_the_start_is_still_looked_at(site):
    tally(site, [0.0])
    person(site, -5)
    report(site)
    assert settled(site)[0]["hits"] == 1


def test_one_who_was_counted_more_than_a_day_before_counts_again(site):
    tally(site)
    person(site, -25 * 3600, track="a")
    person(site, 300, track="a")
    report(site)
    assert settled(site)[0]["false"] == 1


def test_a_zone_redrawn_at_the_very_start_was_so_during_the_whole_check(site):
    site.describe(START, "Walkway", "Drive", shapes={"Walkway": WIDER})
    tally(site, [100])
    person(site, 101)
    report(site)
    [got] = settled(site)
    assert (got["state"], got["hits"], got["redrawn"]) == ("done", 1, None)


def test_a_zone_that_had_the_old_shape_up_to_the_end_was_not_redrawn_during_the_check(site):
    tally(site, [100])
    site.describe(END, "Walkway", "Drive")
    site.describe(END + 2 * M, "Walkway", "Drive", shapes={"Walkway": WIDER})
    report(site)
    [got] = settled(site)
    assert (got["state"], got["redrawn"]) == ("done", format_ts(END + 2 * M))


@pytest.mark.parametrize("since, until", [(END + S, END + 6 * M), (START - 40 * S, START)])
def test_reports_deleted_outside_the_check_are_not_the_reason(site, since, until):
    site.health(START - 50 * S, "failed")
    for second in range(-30, 1801, 30):
        site.health(START + second * S, "failed")
    tally(site, [100])
    site.core.delete_events(START + 30 * M, "ann", since=format_ts(since), until=format_ts(until), prefix="sensor.")
    [got] = settled(site, START + 31 * M)
    assert (got["state"], got["reason"]) == ("void", "not_watched")


def test_each_result_says_itself_whether_its_zone_was_changed(site):
    tally(site, [100])
    report(site)
    settled(site)
    site.describe(at(6), "Walkway", "Drive", shapes={"Walkway": WIDER})
    site.beats(at(6), at(8))
    site.look(at(6) + 10 * M)
    tally(site, [100], start=at(7))
    got = CountChecks(site.core).results(at(8), SHOWN)
    assert [c.get("redrawn") for c in got] == [None, format_ts(at(6))]
    settled(site, at(8))
    assert [c["redrawn"] for c in CountChecks(site.core).results(at(8), SHOWN)] == [None, format_ts(at(6))]
    assert WALK[2] == got[0]["zone"]
