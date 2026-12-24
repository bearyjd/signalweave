"""Tests that kill the mutants of baseline.py that the first tests let live (scripts/mutants_new_modules.py)."""
from datetime import date, timedelta

from signalweave_analytics.baseline import detect_anomalies

MON = date(2026, 1, 5)  # a Monday


def weekly(values, step=7):
    return {(MON + timedelta(days=step * i)).isoformat(): v for i, v in enumerate(values)}


def day(i):
    return (MON + timedelta(days=7 * i)).isoformat()


def last(results):
    return results[-1]


def test_a_day_is_normal_below_the_threshold_and_anomalous_at_it():
    r = detect_anomalies(weekly([10, 10, 10, 15]))
    assert last(r) == {"day": day(3), "value": 15, "baseline": 10, "score": 3.37, "status": "normal", "stratum": "all"}
    assert last(detect_anomalies(weekly([10, 10, 10, 16])))["status"] == "anomaly_high"
    assert last(detect_anomalies(weekly([10, 10, 10, 16])))["score"] == 4.05
    low = last(detect_anomalies(weekly([10, 10, 10, 4])))
    assert low["status"] == "anomaly_low" and low["score"] == -4.05
    exact = 0.6745 * 6 / 1
    assert last(detect_anomalies(weekly([10, 10, 10, 16]), threshold=exact))["status"] == "anomaly_high"
    assert last(detect_anomalies(weekly([10, 10, 10, 16]), threshold=exact + 0.001))["status"] == "normal"
    assert last(detect_anomalies(weekly([10, 10, 10, 10])))["score"] == 0.0


def test_the_spread_is_the_median_absolute_deviation_and_never_zero():
    # history 8, 10, 12: median 10, MAD 2: score of 16 is 0.6745 * 6 / 2 = 2.02, normal
    r = last(detect_anomalies(weekly([8, 10, 12, 16])))
    assert r["baseline"] == 10 and r["score"] == 2.02 and r["status"] == "normal"
    # with a MAD of zero the divisor is 1.0, not 0 and not 2
    assert last(detect_anomalies(weekly([10, 10, 10, 11])))["score"] == 0.67


def test_history_needs_min_history_prior_same_weekday_days():
    assert [x["status"] for x in detect_anomalies(weekly([10, 10, 10]))] == ["insufficient_data"] * 3
    assert last(detect_anomalies(weekly([10, 10, 10, 10])))["status"] == "normal"
    assert last(detect_anomalies(weekly([10, 10, 10, 10]), min_history=4))["status"] == "insufficient_data"
    one = detect_anomalies(weekly([10, 10]), min_history=0)  # no history is never a baseline
    assert [x["status"] for x in one] == ["insufficient_data", "normal"]
    # other weekdays are not history
    mixed = {**weekly([10, 10, 10]), (MON + timedelta(days=22)).isoformat(): 99}  # a Tuesday
    assert last(detect_anomalies(mixed))["status"] == "insufficient_data"


def test_a_day_is_not_part_of_its_own_history_and_later_days_are_not_either():
    r = detect_anomalies(weekly([10, 10, 10, 50, 10, 10]), min_history=3)
    assert r[3]["baseline"] == 10 and r[3]["status"] == "anomaly_high"
    assert r[4]["baseline"] == 10 and r[5]["baseline"] == 10  # 50 is a single outlier of the history


def test_incomplete_days_neither_teach_the_baseline_nor_count_as_drops():
    incomplete = {day(3), day(4), day(5)}
    values = [10, 10, 10, 0, 0, 0, 20]
    r = detect_anomalies(weekly(values), incomplete_days=incomplete)
    assert last(r)["baseline"] == 10 and last(r)["status"] == "anomaly_high"  # zeros of an outage left out
    # the outage day itself: low but not reported as a drop
    assert r[3]["status"] == "suppressed_incomplete_data"
    # nor is one judged that looks normal, or that has no history: it may have been anything
    for values in ([10, 10, 10, 10], [0, 0, 0, 10]):
        ok = detect_anomalies(weekly(values), incomplete_days={day(3)})
        assert last(ok) == {"day": day(3), "value": 10, "status": "suppressed_incomplete_data"}
    assert detect_anomalies(weekly([10]), incomplete_days={day(0)})[0]["status"] == "suppressed_incomplete_data"
    assert last(detect_anomalies(weekly([10, 10, 10, 4]), incomplete_days={day(3)}))["status"] == \
        "suppressed_incomplete_data"
    assert last(detect_anomalies(weekly([10, 10, 10, 16]), incomplete_days={day(3)}))["status"] == \
        "suppressed_incomplete_data"


WET = {day(0): True, day(1): True, day(2): True, day(3): False, day(4): False, day(5): False}


def test_a_day_is_compared_with_days_of_its_own_weather_when_there_are_enough():
    values = [20, 20, 20, 10, 10, 10, 20, 10, 20]
    wet = {**WET, day(6): True, day(7): False, day(8): True}
    r = detect_anomalies(weekly(values), wet_days=wet)
    assert (r[6]["stratum"], r[6]["baseline"], r[6]["status"]) == ("wet", 20, "normal")
    assert (r[7]["stratum"], r[7]["baseline"], r[7]["status"]) == ("dry", 10, "normal")
    assert (r[8]["stratum"], r[8]["baseline"]) == ("wet", 20)
    # the all-days history would have called the same wet day high: the strata keep it normal
    assert last(detect_anomalies(weekly(values[:8] + [30]), wet_days=wet))["status"] == "anomaly_high"


def test_a_stratum_needs_min_history_days_else_all_days_are_used():
    values = [20, 20, 10, 10, 10, 20]
    wet = {day(0): True, day(1): True, day(2): False, day(3): False, day(4): False, day(5): True}
    r = detect_anomalies(weekly(values), wet_days=wet)  # two wet days: not enough, so all five prior days
    assert (r[5]["stratum"], r[5]["baseline"]) == ("all", 10)
    r = detect_anomalies(weekly(values), wet_days=wet, min_history=2)
    assert (r[5]["stratum"], r[5]["baseline"]) == ("wet", 20)
    # a day with no rain observation uses all days, whatever the others were
    r = detect_anomalies(weekly([20, 20, 20, 10, 10, 10, 20]), wet_days=WET)
    assert (r[6]["stratum"], r[6]["baseline"]) == ("all", 15)


def test_days_without_a_rain_observation_are_not_in_either_stratum_and_outage_days_are_left_out():
    wet = {day(1): True, day(2): True, day(3): True, day(4): True}  # day 0 unknown, day 3 incomplete
    r = detect_anomalies(weekly([5, 20, 20, 99, 20, 20]), wet_days={**wet, day(5): True}, incomplete_days={day(3)})
    assert (r[5]["stratum"], r[5]["baseline"]) == ("wet", 20)
    dry = detect_anomalies(weekly([5, 20, 20, 20, 7]), wet_days={day(1): False, day(2): False, day(4): False})
    assert dry[4]["stratum"] == "all"  # two dry days of three needed
    dry = detect_anomalies(weekly([5, 20, 20, 20, 7]), wet_days={day(1): False, day(2): False, day(3): False,
                                                                  day(4): False})
    assert (dry[4]["stratum"], dry[4]["baseline"]) == ("dry", 20)


def test_the_direction_does_not_depend_on_a_threshold_above_one():
    assert last(detect_anomalies(weekly([10, 10, 10, 11]), threshold=0.5))["status"] == "anomaly_high"  # score 0.67
    assert last(detect_anomalies(weekly([10, 10, 10, 9]), threshold=0.5))["status"] == "anomaly_low"
