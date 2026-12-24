"""Tests that kill the mutants of drift.py that the first tests let live (scripts/mutants_new_modules.py)."""
from datetime import date, timedelta

from signalweave_analytics import baseline_drift
from signalweave_analytics.drift import FIX, MAX_STALE_DAYS, MIN_HISTORY_DAYS, TEXT

LAST = date(2026, 12, 17)  # a Thursday


def days(n, end=LAST):
    return [end - timedelta(days=i) for i in range(n)]


def flat(history, recent, *, history_days=35, recent_days=14, end=LAST):
    """{day: count}; `recent` is a number or a function of the day (0 = the oldest of the recent days)."""
    out = {}
    cut = end - timedelta(days=recent_days - 1)
    for d in days(history_days + recent_days, end):
        out[d.isoformat()] = (recent(d) if callable(recent) else recent) if d >= cut else history
    return out


def status(s, skip=None, **kw):
    return baseline_drift(s, skip, **kw)["status"]


def test_the_history_must_have_28_days_before_the_recent_fortnight():
    assert MIN_HISTORY_DAYS == 28 and MAX_STALE_DAYS == 2
    assert status(flat(10, 25, history_days=28)) == "drift"
    assert status(flat(10, 25, history_days=27)) == "not_enough_data"
    # skipped days are not history
    skip = {d.isoformat() for d in days(60)[14:16]}  # two days of the history
    assert status(flat(10, 25, history_days=28), skip) == "not_enough_data"
    assert status(flat(10, 25, history_days=29), skip) == "not_enough_data"
    assert status(flat(10, 25, history_days=30), skip) == "drift"
    assert status(flat(10, 25, history_days=27), min_history=27) == "drift"


def test_ten_recent_days_with_four_in_each_half_are_needed():
    recent = days(14)  # newest first: the newest seven are the second half
    skip = lambda ds: {d.isoformat() for d in ds}  # noqa: E731
    first, second = recent[7:], recent[:7]
    assert status(flat(10, 25), skip(first[:2] + second[:2])) == "drift"  # 10 days left, 5 and 5
    assert status(flat(10, 25), skip(first[:3] + second[:2])) == "not_enough_data"  # 9 left
    assert status(flat(10, 25), skip(first[:3])) == "drift"  # 11 left: 4 in the first half is enough
    assert status(flat(10, 25), skip(first[:4])) == "not_enough_data"  # 10 left, but only 3 in the first half
    assert status(flat(10, 25), skip(second[:4])) == "not_enough_data"  # and the same for the second
    assert status(flat(10, 25), skip(second[:3])) == "drift"


def test_a_weekday_needs_three_days_of_history_to_have_a_baseline():
    s = flat(10, 25)  # 35 days of history: five of each weekday
    mondays = [d for d in days(49)[14:] if d.weekday() == 0]
    keep3 = {d.isoformat() for d in mondays[3:]}  # two Mondays left out... three stay
    r = baseline_drift(s, keep3)
    assert r["status"] == "drift" and r["expected"] == 140  # all 14 recent days have a baseline
    keep2 = {d.isoformat() for d in mondays[2:]}
    r = baseline_drift(s, keep2)
    assert r["status"] == "drift" and r["expected"] == 120 and r["actual"] == 25 * 12  # two Mondays have none


def test_the_halves_are_the_first_and_the_second_week():
    both = flat(10, 25)
    assert status(both) == "drift"
    old = flat(10, lambda d: 25 if d <= LAST - timedelta(days=7) else 10)
    new = flat(10, lambda d: 25 if d > LAST - timedelta(days=7) else 10)
    assert status(old) == "steady" and status(new) == "steady"
    up_then_down = flat(10, lambda d: 25 if d > LAST - timedelta(days=7) else 3)
    assert status(up_then_down) == "steady"  # opposite directions are not one drift
    down_then_up = flat(10, lambda d: 3 if d > LAST - timedelta(days=7) else 25)
    assert status(down_then_up) == "steady"


def test_how_far_off_is_far_enough():
    # history 20 a day: 140 expected a week. Half of that (share 0.5) is 70.
    assert status(flat(20, 30)) == "drift"  # +70 each week: exactly at the share
    r = baseline_drift(flat(20, 30))
    assert (r["direction"], r["expected"], r["actual"]) == ("higher", 280, 420)
    assert status(flat(20, lambda d: 30 if d.weekday() else 29)) == "steady"  # one short in each week
    assert status(flat(20, 10)) == "drift" and baseline_drift(flat(20, 10))["direction"] == "lower"
    assert status(flat(20, lambda d: 10 if d.weekday() else 11)) == "steady"
    # a small change on a small base: the minimum (20 over the fortnight, 10 a week) rules, not the share
    assert status(flat(2, lambda d: 4 if d.weekday() < 3 else 3)) == "drift"  # +10 in each week
    assert status(flat(2, lambda d: 4 if d.weekday() < 2 else 3)) == "steady"  # +9
    assert status(flat(2, 3)) == "steady"  # 7 a week: under the minimum although it is half again
    assert status(flat(10, 12)) == "steady"  # 14 more a week would pass the minimum, but not the share
    assert status(flat(10, 12), share=0.1) == "drift"
    assert status(flat(10, 12), min_diff=40) == "steady" and status(flat(10, 15), min_diff=40) == "drift"


def test_the_fortnight_ends_at_the_newest_day_and_the_site_must_still_be_reporting():
    s = flat(10, 25)
    assert status(s, today=LAST + timedelta(days=MAX_STALE_DAYS)) == "drift"
    assert status(s, today=LAST + timedelta(days=MAX_STALE_DAYS + 1)) == "not_enough_data"
    assert status(s, today=LAST) == "drift"
    # the days go on to today whether anybody was watching or not, so the newest one that can be used decides
    dead = {(LAST - timedelta(days=i)).isoformat() for i in range(2)}
    assert status(s, dead, today=LAST) == "drift"
    assert status(s, dead, today=LAST + timedelta(days=1)) == "not_enough_data"
    # today's partial count is in the data but in `skip`
    more = {**s, (LAST + timedelta(days=1)).isoformat(): 1}
    assert status(more, {(LAST + timedelta(days=1)).isoformat()}) == "drift"
    assert status({}, today=LAST) == "not_enough_data"
    assert status(s, {d for d in s}) == "not_enough_data"


def test_the_text_is_the_fixed_sentence_with_three_numbers():
    r = baseline_drift(flat(10, 25))
    assert r == {"status": "drift", "direction": "higher", "expected": 140 * 2 // 2 * 1, "actual": 350,
                 "text": TEXT.format(days=14, actual=350, expected=140), "fix": FIX}
    gap = {LAST.isoformat(), (LAST - timedelta(days=8)).isoformat()}
    text = baseline_drift(flat(10, 25), gap)["text"]
    assert "on the 12 days without a gap in the last two weeks 300 arrivals" in text
