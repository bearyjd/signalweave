"""Private, caller-supplied baseline exclusions and the synthetic Tactical view."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from signalweave_analytics.metrics import hour_of_week_baseline
from signalweave_analytics.spans import Spans
from signalweave_events import format_ts
from signalweave_sim.journey import START, home_baseline


def test_replay_and_withdrawal():
    weeks = [START - timedelta(weeks=i) for i in range(4)]
    events = [{"timestamp": format_ts(day), "event_type": "vision.vehicle.entered",
               "metadata": {"track_id": str(n)}} for day, count in zip(weeks, (9, 3, 2, 1), strict=True)
              for n in range(count)]
    ordinary = hour_of_week_baseline(events)
    assert ordinary["all"][1][14] == 2.5
    incident = (START, START + timedelta(hours=1))
    private = hour_of_week_baseline(events * 2, incidents=Spans([incident, incident]))
    assert private["all"][1][14] == 2
    assert private["incident_hours"]["all"][1][13:16] == [0, 1, 0]
    assert private["cell_days"]["all"][1][13:16] == [4, 3, 4]
    assert private["days"] == ordinary["days"]
    assert hour_of_week_baseline(events, incidents=Spans()) == ordinary
    assert "incident_hours" not in ordinary


def test_exclusions_zero_arrivals_overlap_and_skip():
    last = START.date().isoformat()
    earlier = START - timedelta(weeks=1)
    first = earlier.date().isoformat()
    spans = Spans([(earlier, earlier), (START, START + timedelta(minutes=70))])
    kwargs = dict(span=(first, last), incidents=spans, outages=Spans([(START, START)]),
                  strata={first: True, last: False}, min_days=1)
    result = hour_of_week_baseline([], **kwargs)
    assert result["incident_hours"]["all"][1][14:16] == [1, 1]
    assert result["outage_hours"]["all"][1][14:16] == [1, 0]
    assert result["incident_hours"]["wet"][1][14:16] == [1, 0]
    assert result["incident_hours"]["dry"][1][14:16] == [0, 1]
    assert result["all"][1][14:16] == [None, 0]
    skipped = hour_of_week_baseline([], skip={first}, **kwargs)
    assert skipped["incident_hours"]["all"][1][14:16] == [0, 1]
    assert hour_of_week_baseline([], incidents=spans)["incident_hours"]["all"][1][14] == 0
    assert hour_of_week_baseline([], incidents=Spans()) == hour_of_week_baseline([])


def test_missing_and_repeated_hours():
    tz = ZoneInfo("America/New_York")
    for day, hour, utc_hour, eligible in [("2026-03-08", 2, 7, 0), ("2026-11-01", 1, 6, 1)]:
        t = datetime.fromisoformat(day).replace(hour=utc_hour, tzinfo=timezone.utc)
        result = hour_of_week_baseline([], tz, span=(day, day), incidents=Spans([(t, t)]))
        assert result["incident_hours"]["all"][6][hour] == 0
        assert result["cell_days"]["all"][6][hour] == eligible


def test_home_history_has_limited_coverage():
    baseline = home_baseline()
    assert baseline["possible"] == 4
    assert baseline["hours"] == [
        {"hour": 14, "median": 2, "eligible": 3, "outages": 0, "incidents": 1},
        {"hour": 15, "median": None, "eligible": 2, "outages": 1, "incidents": 1},
    ]
