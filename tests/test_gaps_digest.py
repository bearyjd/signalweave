"""Tests that kill the mutants of digest.py that the first tests let live (scripts/mutants_new_modules.py)."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from signalweave_analytics import Spans
from signalweave_analytics.digest import NOT_MEASURED, build_digest, hour_floor, hour_report, judge, not_measured_digest
from signalweave_analytics.spans import UNKNOWN, WATCHED, SiteStretch, Stretch
from signalweave_events import format_ts
from test_digest import UTC, H, M, ev, up

S = timedelta(seconds=1)

NOW = datetime(2026, 12, 10, 12, 30, tzinfo=UTC)  # a Thursday
D = datetime(2026, 12, 10, tzinfo=UTC)
FIRST = date(2026, 11, 26)  # a Thursday: two earlier Thursdays (26 Nov, 3 Dec) before NOW


def arrivals(spec):
    """spec: [(time, count)] -> that many arrivals, each its own track."""
    out = []
    for t, n in spec:
        for i in range(n):
            out.append(ev("vision.vehicle.entered", t, track=f"t{len(out)}-{i}-{format_ts(t)}"))
    return out


def history(per_day=((5, 8), (5, 8))):
    """Thursdays 26 Nov and 3 Dec: 5 arrivals at 09:xx and 8 at 10:xx."""
    days = [datetime(2026, 11, 26, tzinfo=UTC), datetime(2026, 12, 3, tzinfo=UTC)]
    return arrivals([(d + 9 * H + 5 * M, a) for d, (a, _) in zip(days, per_day, strict=True)] +
                    [(d + 10 * H + 5 * M, b) for d, (_, b) in zip(days, per_day, strict=True)] +
                    [(d + 8 * H + 5 * M, 0) for d in days])


def test_a_whole_digest_with_every_edge_of_the_window():
    start, end = D - 12 * H, D + 12 * H
    evs = history() + arrivals([(D + 9 * H + 5 * M, 20),  # busier than the 5 of earlier Thursdays
                                (start, 1),  # exactly at the start: counted
                                (end, 1),  # exactly at the end: the next window's
                                (D + 3 * H, 2), (D + 8 * H + 5 * M, 15)])  # 8h: busier than usual too
    # visits: 30 min and 10 min inside the window (median 20 min); one that began before it; one that ends at its end
    for tid, a, b in [("v1", D + 4 * H, D + 4 * H + 30 * M), ("v2", start, start + 10 * M + 50 * S),
                      ("v3", start - 20 * M, start + 5 * M), ("v4", end - 10 * M, end)]:
        evs += [ev("vision.vehicle.entered", a, track=tid), ev("vision.vehicle.exited", b, track=tid)]
    def gap(a, b, some):
        return SiteStretch(a, b, UNKNOWN, some)

    def fine(a, b):
        return SiteStretch(a, b, WATCHED, True)
    first = D - 20 * 24 * H  # one gap ends before the window, one touches three of its hours, one goes on after it
    site = [fine(first, D - 30 * H), gap(D - 30 * H, D - 29 * H, False), fine(D - 29 * H, D + 2 * H + 30 * M),
            gap(D + 2 * H + 30 * M, D + 4 * H, False), fine(D + 4 * H, D + 11 * H), gap(D + 11 * H, NOW, True)]
    sensors = {("n1", "n1-cam"): [Stretch(D - 30 * H, D - 29 * H, UNKNOWN), Stretch(D - 29 * H, D, WATCHED),
                                  Stretch(D + 2 * H + 30 * M, D + 4 * H, UNKNOWN)],
               ("", "s0"): [Stretch(D + 11 * H, NOW, UNKNOWN)], ("n1", "fine"): [Stretch(first, NOW, WATCHED)]}
    dg = build_digest(evs, UTC, now=NOW, site=site, sensors=sensors, first_day=FIRST, min_days=2)
    assert dg["window"] == {"start": "2026-12-09T12:00:00Z", "end": "2026-12-10T12:00:00Z", "hours": 24,
                            "timezone": "UTC"}
    assert dg["arrivals"] == 41 and dg["visits"] == 2 and dg["dwell_median_s"] == 1225.0
    assert dg["camera_report_hours"] == 23  # all but the one hour in which no camera was watched at all
    assert dg["counts"] == {"normal": 6, "unusual_high": 2, "unusual_low": 1, "incomplete": 3,
                            "insufficient_data": 12}
    assert [(h["start"], h["status"]) for h in dg["unusual"]] == [("2026-12-10T08:00:00Z", "unusual_high"),
                                                                  ("2026-12-10T09:00:00Z", "unusual_high"),
                                                                  ("2026-12-10T10:00:00Z", "unusual_low")]
    assert dg["gaps"] == [{"node_id": "", "sensor_id": "s0", "incomplete_hours": 1, "minutes": 60},
                          {"node_id": "n1", "sensor_id": "n1-cam", "incomplete_hours": 2, "minutes": 90}]
    assert dg["lines"] == [
        "Arrivals: 41 in the 24 hours from 2026-12-09T12:00:00Z to 2026-12-10T12:00:00Z.",
        "Typical stay: 20.4 minutes over 2 visits.",
        "Unusual hours: 3 (2 busier, 1 quieter than usual).",
        "Hours not judged because not every camera is known to have been watching: 3. They are left out of the typical "
        "values.",
        "Hours with too little history to judge: 12.",
        "Sensors with gaps: /s0 (60 min), n1/n1-cam (90 min)."]


def test_a_quiet_day_says_so_in_each_line():
    dg = build_digest([], UTC, now=NOW, **up(NOW), first_day=None)
    assert dg["lines"] == [
        "Arrivals: 0 in the 24 hours from 2026-12-09T12:00:00Z to 2026-12-10T12:00:00Z.",
        "Typical stay: no completed visit to time.", "Unusual hours: none.",
        "No gap over 15 minutes known.",
        "Hours with too little history to judge: 24."]
    assert dg["counts"]["insufficient_data"] == 24 and dg["gaps"] == [] and dg["dwell_median_s"] is None


def test_time_that_no_stretch_covers_was_not_watched():
    site = [SiteStretch(D - 20 * 24 * H, D + 11 * H, WATCHED, True)]
    gone = {("n1", "n1-cam"): [Stretch(D + 11 * H, NOW, UNKNOWN)]}
    dg = build_digest([], UTC, now=NOW, site=site, sensors=gone, first_day=None)
    assert dg["gaps"] == [{"node_id": "n1", "sensor_id": "n1-cam", "incomplete_hours": 1, "minutes": 60}]
    assert dg["counts"]["incomplete"] == 1


def test_the_hour_is_judged_against_earlier_same_weekday_days_only():
    evs = history() + arrivals([(D + 9 * H + 5 * M, 20)])
    # today (the 10th) is not part of its own history; two earlier Thursdays are enough for min_days=2
    rows = hour_report(evs, UTC, start=D + 9 * H, hours=1, spans=Spans(), first_day=FIRST, min_days=2)
    assert rows[0]["status"] == "unusual_high" and rows[0]["typical"] == 5
    # a first day of 3 December leaves one earlier Thursday, and min_days=1 judges by it alone
    one = hour_report(evs, UTC, start=D + 9 * H, hours=1, spans=Spans(), first_day=date(2026, 12, 3), min_days=1)
    assert one[0]["status"] == "unusual_high" and one[0]["typical"] == 5
    # the default needs three
    assert hour_report(evs, UTC, start=D + 9 * H, hours=1, spans=Spans(), first_day=FIRST)[0]["status"] == \
        "insufficient_data"
    more = evs + arrivals([(datetime(2026, 11, 19, 9, 5, tzinfo=UTC), 5)])
    assert hour_report(more, UTC, start=D + 9 * H, hours=1, spans=Spans(), first_day=date(2026, 11, 19))[0][
        "status"] == "unusual_high"
    # no zero or negative minimum turns "no history" into a baseline
    assert hour_report(evs, UTC, start=D + 9 * H, hours=1, spans=Spans(), first_day=D.date(), min_days=0)[0][
        "status"] == "insufficient_data"


def test_one_visit_counts_once_an_hour_and_the_window_edges_are_half_open():
    t = D + 9 * H
    evs = [ev("vision.vehicle.entered", t + 1 * M, track="a"), ev("vision.vehicle.entered", t + 2 * M, track="a"),
           ev("vision.vehicle.entered", t + 3 * M, track="a", node="n2"),  # same track, another node
           ev("vision.vehicle.entered", t + 61 * M, track="a"),  # the same track an hour later
           ev("vision.vehicle.entered", t, track="edge"), ev("vision.vehicle.entered", t + 2 * H, track="end")]
    rows = hour_report(evs, UTC, start=t, hours=2, spans=Spans(), first_day=None)
    assert [r["count"] for r in rows] == [3, 1]  # start counted; the instant `end` is not


def test_an_hour_that_touches_an_outage_is_incomplete_and_one_just_after_is_not():
    spans = Spans([(D + 9 * H + 30 * M, D + 10 * H)])
    rows = hour_report([], UTC, start=D + 8 * H, hours=4, spans=spans, first_day=None)
    assert [r["status"] for r in rows] == ["insufficient_data", "incomplete", "insufficient_data",
                                           "insufficient_data"]


def test_judge_edges():
    score = 0.6745 * 10 / 1
    assert judge(10, [0, 0, 0], score)["status"] == "unusual_high"  # exactly at the threshold is unusual
    assert judge(10, [0, 0, 0], score + 0.01)["status"] == "normal"
    assert judge(0, [10, 10, 10], 3.5)["status"] == "unusual_low"
    assert judge(10, [10, 10, 10], 3.5)["status"] == "normal"  # score 0 is neither
    assert judge(6, [0, 0, 0], 3.5) == {"status": "unusual_high", "expected": [0.0, 5.2], "typical": 0}
    low = judge(5, [1, 1, 1], 3.5)  # the lower end of the range never goes below 0
    assert low["expected"] == [0.0, 6.2]
    mid = judge(3, [2, 4, 6, 8], 3.5)  # med 5, mad 2
    assert mid["expected"] == [0.0, 15.4] and mid["status"] == "normal"
    assert judge(4, [20, 22, 24, 26, 28], 1.0)["expected"] == [24 - round(1.0 * 2 / 0.6745, 1),
                                                              round(24 + 1.0 * 2 / 0.6745, 1)]


def test_hour_floor_goes_by_the_zones_own_offset():
    now = datetime(2026, 12, 10, 12, 45, 30, 500000, tzinfo=UTC)
    assert hour_floor(now, UTC) == datetime(2026, 12, 10, 12, tzinfo=UTC)
    # 18:15 in Kolkata (+5:30): the local hour began at 12:30 UTC
    assert hour_floor(now, ZoneInfo("Asia/Kolkata")) == datetime(2026, 12, 10, 12, 30, tzinfo=UTC)
    assert hour_floor(datetime(2026, 12, 10, 12, 30, tzinfo=UTC), ZoneInfo("Asia/Kolkata")) == \
        datetime(2026, 12, 10, 12, 30, tzinfo=UTC)
    # 18:30 in Kathmandu (+5:45): its local hour began at 18:00, which is 12:15 UTC (a flipped sign gives 12:00)
    assert hour_floor(now, ZoneInfo("Asia/Kathmandu")) == datetime(2026, 12, 10, 12, 15, tzinfo=UTC)
    # 07:45 in New York (-5): the same instant, minutes on the hour
    assert hour_floor(now, ZoneInfo("America/New_York")) == datetime(2026, 12, 10, 12, tzinfo=UTC)
    assert hour_floor(datetime(2026, 12, 10, 12, 0, 0, 1, tzinfo=UTC), UTC) == datetime(2026, 12, 10, 12, tzinfo=UTC)
    assert hour_floor(datetime(2026, 12, 10, 12, tzinfo=UTC), UTC) == datetime(2026, 12, 10, 12, tzinfo=UTC)
    assert hour_floor(datetime(1969, 12, 31, 23, 59, tzinfo=UTC), UTC) == datetime(1969, 12, 31, 23, tzinfo=UTC)


def test_not_measured_digest_has_the_shape_of_a_digest_and_no_number():
    dg = not_measured_digest(ZoneInfo("America/New_York"), now=NOW, hours=3)
    assert dg["window"] == {"start": "2026-12-10T09:00:00Z", "end": "2026-12-10T12:00:00Z", "hours": 3,
                            "timezone": "America/New_York"}
    assert dg["hours"] == [{"start": f"2026-12-10T{h:02d}:00:00Z", "local": f"2026-12-10 {h - 5:02d}:00",
                            "count": None, "status": "not_measured", "expected": None} for h in (9, 10, 11)]
    assert dg["arrivals"] is None and dg["dwell_median_s"] is None and dg["visits"] == 0
    assert dg["camera_report_hours"] == 0 and dg["unusual"] == [] and dg["gaps"] == []
    assert set(dg["counts"]) == {"normal", "unusual_high", "unusual_low", "incomplete", "insufficient_data"}
    assert not any(dg["counts"].values())
    assert dg["lines"] == [f"Arrivals, typical stay and unusual hours: {NOT_MEASURED}"]
    assert len(not_measured_digest(UTC, now=NOW)["hours"]) == 24  # a day by default
    assert format_ts(NOW)  # (the module's own clock helpers are the ones the rows use)
    assert timedelta(0) == H - H


def test_the_direction_of_an_unusual_hour_does_not_depend_on_a_large_threshold():
    assert judge(1, [0, 0, 0], 0.5)["status"] == "unusual_high"  # score 0.67
    assert judge(0, [1, 1, 1], 0.5)["status"] == "unusual_low"
