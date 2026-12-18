"""The learning-progress computation: history collected against what each feature needs."""
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from signalweave_analytics import hour_of_week_baseline, learning_progress

NO_WEATHER = {"wet": {"days": 0}, "dry": {"days": 0}, "enough_data": False}


def run(daily, today, skip=None, tz="UTC", weather=NO_WEATHER, min_history=3):
    skip = set(skip or ()) | {today.isoformat()}
    span = (min(daily), max(daily)) if daily else None
    base = hour_of_week_baseline([], ZoneInfo(tz), skip=skip, span=span)
    out = learning_progress(daily=daily, skip=skip, baseline=base, weather=weather, today=today,
                            min_history=min_history, tz=ZoneInfo(tz))
    return {f["id"]: f for f in out["features"]}, out


def days(first, n, value=5):
    return {(first + timedelta(i)).isoformat(): value for i in range(n)}


def test_empty_database():
    f, out = run({}, date(2026, 3, 4))  # a Wednesday
    a = f["anomaly_baseline"]
    assert (a["status"], a["collected"], a["needed"]) == ("no_data", 0, 3)
    # Wednesdays 4th, 11th, 18th complete; judged on the 25th
    assert a["weekday"] == 2 and a["first_result"] == "2026-03-25"
    assert a["text"] == "Anomaly baseline: no history yet; the first result can come on 2026-03-25 at the earliest."
    h = f["hour_of_week"]
    assert h["status"] == "no_data" and h["cells_ready"] == 0
    assert h["complete_on"] == "2026-03-25"  # Tuesdays 10th, 17th, 24th are the last to arrive; usable once over
    assert f["rain_comparison"]["status"] == "no_data"
    assert out["gap_days"] == 0 and out["complete_days_by_weekday"] == [0] * 7


def test_one_of_three_same_weekdays():
    # Monday 2026-03-02 collected; today is Wednesday the 4th (not over, so it does not count)
    f, _ = run(days(date(2026, 3, 2), 3), date(2026, 3, 4))
    a = f["anomaly_baseline"]
    assert a["status"] == "collecting" and (a["collected"], a["needed"]) == (1, 3)
    assert a["weekday"] == 0 and a["first_result"] == "2026-03-23"  # Mondays 9th and 16th complete it; judged 23rd
    assert a["text"] == ("Anomaly baseline: 1 of 3 same weekdays collected (Monday); "
                         "first result expected on 2026-03-23 if no more data is missed.")


def test_three_weeks_make_every_weekday_ready():
    f, _ = run(days(date(2026, 2, 23), 21), date(2026, 3, 16))
    assert f["anomaly_baseline"]["status"] == "ready" and f["anomaly_baseline"]["ready_weekdays"] == 7
    assert f["anomaly_baseline"]["first_result"] is None
    h = f["hour_of_week"]
    assert (h["status"], h["cells_ready"], h["complete_on"]) == ("ready", 168, None)


def test_partial_week_reports_the_slowest_weekday():
    f, _ = run(days(date(2026, 2, 23), 17), date(2026, 3, 12))  # Mon..Wed have 3 days, the rest 2
    h = f["hour_of_week"]
    assert h["status"] == "collecting" and h["collected"] == 3 and h["cells_ready"] == 72
    # Thursday today is not counted; Thu/Fri/Sat/Sun each need one more: Sunday the 15th is last, over on the 16th
    assert h["complete_on"] == "2026-03-16"
    assert f["anomaly_baseline"]["status"] == "ready" and f["anomaly_baseline"]["ready_weekdays"] == 3


def test_gap_days_do_not_count_and_push_the_date_back():
    daily = {"2026-03-02": 5, "2026-03-09": 5}  # two Mondays; today is the third
    f_ok, out_ok = run(daily, date(2026, 3, 16))
    f_gap, out = run(daily, date(2026, 3, 16), skip={"2026-03-09"})  # the second Monday had an outage
    assert (f_ok["anomaly_baseline"]["collected"], f_ok["anomaly_baseline"]["first_result"]) == (2, "2026-03-23")
    assert (f_gap["anomaly_baseline"]["collected"], f_gap["anomaly_baseline"]["first_result"]) == (1, "2026-03-30")
    assert out_ok["gap_days"] == 0 and out["gap_days"] == 1  # today is not a gap
    assert out["complete_days_by_weekday"][0] == 1


def test_a_quiet_day_with_zero_arrivals_counts():
    f, _ = run({"2026-03-02": 0, "2026-03-03": 0}, date(2026, 3, 4))
    assert f["anomaly_baseline"]["collected"] == 1  # the Monday, not skipped, counts at 0


def test_spring_forward_dates_are_calendar_days():
    # today is the 23-hour Sunday (not over); 22 Feb and 1 March are collected; the third completes tonight
    today = date(2026, 3, 8)
    ny = run(days(date(2026, 2, 22), 14), today, tz="America/New_York")
    a = ny[0]["anomaly_baseline"]
    assert ny[1]["complete_days_by_weekday"][6] == 2
    assert (a["weekday"], a["collected"], a["first_result"]) == (6, 2, "2026-03-15")  # one week of dates, 167 hours
    assert run(days(date(2026, 2, 22), 14), today, tz="UTC")[0]["anomaly_baseline"] == a  # the zone does not matter


def test_expected_date_across_the_clock_change_is_whole_weeks():
    # one Saturday collected, today Saturday 2026-03-07; the next two Saturdays straddle the change (8 March)
    f, _ = run(days(date(2026, 2, 28), 1), date(2026, 3, 7), tz="America/New_York")
    a = f["anomaly_baseline"]
    assert (a["weekday"], a["collected"], a["first_result"]) == (5, 1, "2026-03-21")
    # fall back: collected 24 Oct, today Saturday 31 Oct (day before 1 Nov), judged two Saturdays on
    f, _ = run(days(date(2026, 10, 24), 1), date(2026, 10, 31), tz="America/New_York")
    assert f["anomaly_baseline"]["first_result"] == "2026-11-14"


def test_a_missing_hour_keeps_a_cell_back_and_says_so():
    # three full weeks 22 Feb to 14 Mar in New York: the Sunday 8 March has no 02:00, so Sunday 02:00 has 2 days
    daily = days(date(2026, 2, 22), 21)
    f, _ = run(daily, date(2026, 3, 15), tz="America/New_York")
    h = f["hour_of_week"]
    assert h["status"] == "partial" and h["cells_ready"] == 167
    assert h["text"].startswith("Hour-of-week baseline: 167 of 168 hours ready; a few hours need one more day")
    assert run(daily, date(2026, 3, 15), tz="UTC")[0]["hour_of_week"]["status"] == "ready"


def test_rain_comparison_counts():
    wx = {"wet": {"days": 1}, "dry": {"days": 4}, "enough_data": False}
    r = run(days(date(2026, 3, 2), 5), date(2026, 3, 8), weather=wx)[0]["rain_comparison"]
    assert r["status"] == "collecting"
    assert r["text"] == "Rain comparison: 1 wet and 4 dry days collected, 3 of each needed; it depends on the weather."
    wx = {"wet": {"days": 3}, "dry": {"days": 4}, "enough_data": True}
    assert run({}, date(2026, 3, 8), weather=wx)[0]["rain_comparison"]["status"] == "ready"


def test_settings_follow_the_detectors():
    f, _ = run(days(date(2026, 3, 2), 7), date(2026, 3, 9), min_history=1)
    assert f["anomaly_baseline"]["status"] == "ready" and f["anomaly_baseline"]["needed"] == 1
    f, _ = run({}, date(2026, 3, 9), min_history=0)  # the detector raises 0 to 1
    assert f["anomaly_baseline"]["needed"] == 1


def _first_complete_date(daily, skip, today, tz, min_days=3):
    """The first date on which hour_of_week_baseline is complete, adding complete days as time passes."""
    zone = ZoneInfo(tz)
    for n in range(1, 120):
        x = today + timedelta(n)
        grown = dict(daily) | {(today + timedelta(i)).isoformat(): 5 for i in range(n)} | {x.isoformat(): 5}
        sk = {d for d in skip if d < today.isoformat()} | {x.isoformat()}
        base = hour_of_week_baseline([], zone, skip=sk, span=(min(grown), max(grown)), min_days=min_days)
        if all(c is not None for row in base["all"] for c in row):
            return x
    return None


def test_hour_of_week_date_is_the_first_day_the_baseline_is_complete():
    import random
    rng = random.Random(20260311)
    zones = ["UTC", "America/New_York", "Europe/London", "Australia/Lord_Howe", "Australia/Sydney", "Asia/Kolkata"]
    starts = [date(2026, 3, 1), date(2026, 3, 20), date(2026, 10, 20), date(2026, 3, 22), date(2026, 4, 1)]
    checked = 0
    while checked < 480:
        tz = zones[checked % len(zones)]
        today = rng.choice(starts) + timedelta(rng.randrange(0, 12))
        n = rng.randrange(0, 10)
        daily = {(today - timedelta(i)).isoformat(): 5 for i in range(1, n + 1) if rng.random() < 0.85}
        skip = {d for d in daily if rng.random() < 0.15}
        f, _ = run(daily, today, skip=skip, tz=tz)
        h = f["hour_of_week"]
        assert h["status"] in ("no_data", "collecting", "ready", "partial"), h
        if h["status"] in ("no_data", "collecting"):
            want = _first_complete_date(daily, skip | {today.isoformat()}, today, tz)
            assert h["complete_on"] == want.isoformat(), (tz, today, sorted(daily), sorted(skip), h, want)
        checked += 1


def test_spring_forward_in_the_window_moves_the_hour_of_week_date_a_day():
    # New York, today Wednesday 2026-03-11, three days collected: the 8 March Sunday has 23 hours
    f, _ = run(days(date(2026, 3, 8), 3), date(2026, 3, 11), tz="America/New_York")
    assert f["hour_of_week"]["complete_on"] == "2026-03-30"
    assert run(days(date(2026, 3, 8), 3), date(2026, 3, 11), tz="UTC")[0]["hour_of_week"]["complete_on"] == "2026-03-29"
