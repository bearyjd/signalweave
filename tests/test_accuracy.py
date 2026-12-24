"""The matching rule of the count check (ADR-0030): a person's taps against a camera's counts. Pure functions."""
import importlib.util
import random
import sys
from functools import cache
from pathlib import Path

import pytest
from signalweave_adapter_vision.tracker import Tracker
from signalweave_analytics.accuracy import AFTER_S, BEFORE_S, CLOSE_S, Tally, judge, match, of_hundred, wilson

LONG = 1200.0


def fits(tap, event):
    return -5 <= event - tap <= 10


def most_pairs(taps, events):
    """By trying everything."""
    @cache
    def best(i, used):
        if i == len(taps):
            return 0
        return max(best(i + 1, used), *(1 + best(i + 1, used | {j}) for j, e in enumerate(events)
                                        if j not in used and fits(taps[i], e)), 0)
    return best(0, frozenset())


def test_no_other_way_of_pairing_gives_more_pairs():
    rng = random.Random(4)
    for _ in range(3000):
        taps, events = (tuple(sorted(float(rng.randrange(0, 60)) for _ in range(rng.randrange(7)))) for _ in range(2))
        pairs = match(taps, events)
        assert len(pairs) == most_pairs(taps, events), (taps, events)
        assert len(set(pairs.values())) == len(pairs) and all(fits(taps[i], events[j]) for i, j in pairs.items())


@pytest.mark.parametrize("late, fits_", [(-5.0, True), (-5.001, False), (0.0, True), (10.0, True), (10.001, False)])
def test_the_window_of_a_tap(late, fits_):
    assert (BEFORE_S, AFTER_S, CLOSE_S) == (5, 10, 15)
    assert bool(match([100.0], [100.0 + late])) is fits_
    t = judge([100.0], [100.0 + late], LONG)
    assert (t.hits, t.misses, t.false) == ((1, 0, 0) if fits_ else (0, 1, 1))


def test_the_window_leaves_room_for_the_delay_of_the_tracker():
    assert Tracker([]).min_span_s < AFTER_S / 2


def test_the_order_of_the_lists_does_not_matter():
    assert judge([300.0, 100.0], [303.0, 101.0], LONG) == judge([100.0, 300.0], [101.0, 303.0], LONG)


def test_a_pass_that_was_counted_twice_is_one_hit_and_one_false_count():
    assert judge([100.0], [102.0, 104.0], LONG) == Tally(1, 1, 0, 1, 0, 0)


def test_two_at_once_of_whom_one_was_counted():
    assert judge([100.0, 100.0], [102.0], LONG) == Tally(2, 1, 1, 0, 0, 2)


@pytest.mark.parametrize("event, false", [
    (9.999, 0), (10.0, 1), (LONG - 5, 1), (LONG - 4.999, 0), (LONG + 9, 0), (-3, 0)])
def test_a_count_near_the_ends_of_the_check_is_not_called_false(event, false):
    """The person may have been too early or too late to tap for it."""
    assert judge([], [event], LONG) == Tally(0, 0, 0, false, 0, 0)


def test_a_count_shortly_after_the_end_or_before_the_start_still_is_a_hit():
    assert judge([LONG - 1], [LONG + 8.5], LONG).hits == 1
    assert judge([1.0], [-3.0], LONG).hits == 1


def test_a_pass_from_a_time_that_was_not_watched_is_not_judged_hit_or_miss():
    gap = [(200.0, 300.0)]
    hit, miss = judge([250.0], [252.0], LONG, gap), judge([250.0], [], LONG, gap)
    assert hit == miss == Tally(1, 0, 0, 0, 1, 0)
    assert judge([100.0, 250.0], [101.0], LONG, gap) == Tally(2, 1, 0, 0, 1, 0)


@pytest.mark.parametrize("tap, judged", [(190.0, True), (190.001, False), (304.999, False), (305.0, True)])
def test_a_pass_is_judged_only_if_its_whole_window_was_watched(tap, judged):
    assert judge([tap], [], LONG, [(200.0, 300.0)]).misses == judged


@pytest.mark.parametrize("event, false", [(195.0, 1), (195.001, 0), (309.999, 0), (310.0, 1)])
def test_a_count_is_false_only_if_its_whole_possible_time_was_watched(event, false):
    assert judge([], [event], LONG, [(200.0, 300.0)]).false == false


def test_passes_close_together_are_counted_as_such():
    assert judge([0.0, 15.0, 30.0], [], LONG).close == 0
    assert judge([0.0, 14.999, 30.0], [], LONG).close == 2
    assert judge([0.0, 10.0, 20.0, 100.0], [], LONG).close == 3


def test_the_range_is_the_one_of_the_camera_report():
    path = Path(__file__).resolve().parents[1] / "scripts/camera_report.py"
    spec = importlib.util.spec_from_file_location("camera_report_ranges", path)
    report = sys.modules[spec.name] = importlib.util.module_from_spec(spec)  # dataclasses look it up
    spec.loader.exec_module(report)
    for n in (1, 2, 10, 20, 237):
        for k in range(n + 1):
            assert wilson(k, n) == pytest.approx(report.wilson(k, n), abs=1e-12)


def test_the_range_is_rounded_outwards_and_given_only_from_ten_passes_on():
    assert of_hundred(18, 20) == (69, 98)  # 69.9 to 97.2
    assert of_hundred(10, 10) == (72, 100) and of_hundred(0, 10) == (0, 28)
    assert of_hundred(9, 9) is None and of_hundred(0, 0) is None
