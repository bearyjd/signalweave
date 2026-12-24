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


def put_row(site, text):
    with site.core.db:
        site.core.db.execute(site.core.storage.upsert_setting_sql, ("countchecks", text))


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


@pytest.mark.sqlite_only(reason="reads the files of SQLite")
def test_so_do_those_of_a_check_that_got_its_result(tmp_path):
    site = Site(CoreService(str(tmp_path / "core.db"), node_rate=0))
    site.running(5, "Walkway")
    tally(site, [100.123], 200)
    checks = CountChecks(site.core)
    checks.tidy(START + 9 * M)  # notes the time, so that the next look has nothing to do but the result
    site.health(START + 9 * M)
    assert any(b"100123" in p.read_bytes() for p in tmp_path.iterdir())
    checks.tidy(START + 12 * M)
    assert checks.results(START + 12 * M, SHOWN)[0]["state"] == "done"
    assert not any(b"100123" in p.read_bytes() for p in tmp_path.iterdir())
    site.core.close()


def test_the_time_is_noted_every_five_minutes_and_not_at_each_look(site):
    tally(site, [100], 200)
    noted = lambda: json.loads(row(site))[0]["seen"]  # noqa: E731
    first = noted()
    CountChecks(site.core).tidy(START + 499 * S)
    assert noted() == first
    CountChecks(site.core).tidy(START + 500 * S)
    assert noted() == format_ts(START + 500 * S)


@pytest.mark.parametrize("late, state", [(3.0, "done"), (3.1, "settling")])
def test_a_report_vouches_for_the_clock_if_it_came_within_three_seconds(site, late, state):
    tally(site, [100])
    report(site, END)
    site.health(END + 60 * S, came=END + (60 + late) * S)
    assert settled(site, END + (150 + late) * S)[0]["state"] == state


def test_a_report_that_vouches_is_waited_for_as_long_as_one_would_count(site):
    tally(site, [100])
    report(site, END)
    site.health(END + 60 * S, came=END + 90 * S)
    assert settled(site, END + 10 * M + 89 * S)[0]["state"] == "settling"
    [got] = settled(site, END + 10 * M + 90 * S)
    assert (got["state"], got["reason"]) == ("void", "clock")


@pytest.mark.parametrize("ahead, state", [(3.0, "done"), (3.1, "void")])
def test_a_clock_that_was_wrong_only_during_the_check_is_seen_if_it_was_fast(site, ahead, state):
    tally(site, [100])
    report(site)
    site.health(START + 7 * M, came=START + 7 * M - ahead * S)
    assert settled(site)[0]["state"] == state


def test_a_clock_that_could_not_be_checked_before_the_start_gives_no_result(site):
    """The last report is up to 15 minutes old, so the camera is known to have been watching."""
    start = START + H
    tally(site, [100], start=start)
    site.beats(at(5) + 5 * M, start - 10 * M - 7 * S)
    site.beats(start + 2 * M, start + 35 * M)
    [got] = settled(site, start + 36 * M)
    assert (got["state"], got["reason"]) == ("void", "clock")
    assert "hits" not in got


def damage(**kw):
    return lambda c: {**{k: v for k, v in c.items() if kw.get(k) != "gone"},
                      **{k: v for k, v in kw.items() if v != "gone"}}


DAMAGED = [
    *(damage(**{key: "gone"}) for key in ("id", "node", "sensor", "zone", "by", "kind", "simulated", "started",
                                          "contact", "seen", "ended")),
    *(damage(**{key: 7}) for key in ("id", "node", "sensor", "zone", "by", "kind", "started", "contact", "seen",
                                     "ended")),
    damage(kind="bird"), damage(kind=[]), damage(simulated=1), damage(started="soon"), damage(contact=None),
    damage(seen="0001-01-01T00:00:00Z"), damage(seen="9999-12-31T23:59:59Z"), damage(ended="x"),
    damage(ended="9999-12-31T23:59:59Z"), damage(taps=[654321]), damage(taps={"1": "654321"}), damage(taps={"1": True}),
    lambda c: None, lambda c: "taps", lambda c: [c], lambda c: 654321]


@pytest.mark.parametrize("n", range(len(DAMAGED)))
def test_a_record_that_cannot_be_read_goes_and_stops_nothing(site, n):
    tally(site, [654.321], start=START - H)
    done = tally(site, [100])
    person(site, 101)
    report(site)
    bad, good = json.loads(row(site))
    put_row(site, json.dumps([DAMAGED[n](bad), good]))
    checks = CountChecks(site.core)
    assert [c["id"] for c in checks.results(START + 30 * M, SHOWN)] == [done]
    assert [(c["id"], c["state"], c["hits"]) for c in settled(site)] == [(done, "done", 1)]
    assert "654321" not in row(site) and len(json.loads(row(site))) == 1


@pytest.mark.parametrize("key, value", [
    ("passes", "gone"), ("passes", None), ("rule", "gone"), ("reason", "gone"), ("reason", "bird"), ("ended", None),
    ("ended", "0001-01-01T00:00:00Z"), *((k, "gone") for k in sorted(countcheck.TOTALS))])
def test_nor_does_a_result_that_cannot_be_read(site, key, value):
    tally(site, [100])
    report(site)
    settled(site)
    put_row(site, json.dumps([damage(**{key: value})(json.loads(row(site))[0])]))
    assert CountChecks(site.core).results(START + 30 * M, SHOWN) == []
    CountChecks(site.core).tidy(START + 30 * M)
    assert json.loads(row(site)) == []


@pytest.mark.parametrize("reason", ["clock", "not_watched", "redrawn", "software", "deleted", "no_report"])
def test_every_reason_is_known(site, reason):
    tally(site, [100])
    report(site)
    settled(site)
    [check] = json.loads(row(site))
    kept = {k: v for k, v in check.items() if k not in countcheck.TOTALS}
    put_row(site, json.dumps([{**kept, "reason": reason}]))
    assert settled(site)[0]["reason"] == reason


@pytest.mark.parametrize("text", ["", "{", "null", "7", '{"taps": {"1": 654321}}', '"654321"'])
def test_a_row_that_cannot_be_read_is_begun_again(site, text):
    put_row(site, text)
    checks = CountChecks(site.core)
    assert checks.results(START, SHOWN) == []
    checks.tidy(START)
    assert row(site) == "[]"
    begun(site)
    assert len(checks.results(START, SHOWN)) == 1


def test_a_deletion_takes_a_record_that_cannot_be_read_along(site):
    put_row(site, '[{"taps": {"1": 654321}}]')
    assert countcheck.node_forgotten(site.core, "other") is True
    assert row(site) == "[]"


def test_a_record_that_cannot_be_read_is_told_in_the_log(site, caplog):
    begun(site)
    CountChecks(site.core).tidy(START)
    assert "count check" not in caplog.text
    put_row(site, '[{"taps": {"1": 654321}}]')
    CountChecks(site.core).tidy(START)
    assert "1 count checks cannot be read" in caplog.text and "654321" not in caplog.text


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
