"""The summary, the digest, the learning progress and the drift check leave out the days and hours that nobody watched,
the same ones everywhere, and none of them shows such a day as a quiet one (ADR-0029). Everything here is made up."""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from coverage_site import T0, D, H, M, Site, at
from signalweave_core import CoreService, homeassistant
from signalweave_core import arrivals as arrivals_module
from signalweave_core.arrivals import arrivals, coverage_json
from signalweave_core.attention import Attention
from signalweave_events import make_event

UTC = timezone.utc
PW = "correct horse battery"
HEADER = {"x-signalweave": "1"}
DAY = 24


@pytest.fixture
def site():
    s = Site()
    yield s
    s.core.close()


def ask(site, since, now, tz=UTC, **kw):
    return arrivals(site.core, at(since), at(now), tz, kw.pop("synthetic", None), **kw)


def day(n):
    return (T0 + n * D).date().isoformat()


def test_the_days_of_a_dead_camera_go_on_to_today_and_are_left_out(site):
    site.beats(0, 2 * DAY)
    site.describe(0)
    for hour in (9, 33):
        site.car(hour)
    site.look(2 * DAY)
    got = ask(site, 0, 5.5 * DAY)
    assert got.daily == {day(0): 1, day(1): 1, day(2): 0, day(3): 0, day(4): 0, day(5): 0}
    assert got.skip == {day(2), day(3), day(4), day(5)}
    for since in (3 * DAY, 4 * DAY):  # silent for the whole window: it used to be no gap at all
        got = ask(site, since, 5.5 * DAY)
        assert got.daily and set(got.daily) == got.skip and got.spans.hits(at(since), at(since + 1))


def test_a_site_without_a_camera_or_an_event_has_no_days(site):
    site.look(1)
    assert ask(site, 0, 3 * DAY).daily == {}
    assert ask(site, 0, 3 * DAY).skip == {day(3)}  # today never teaches anything


def test_the_days_begin_with_the_first_camera_or_event_and_a_day_that_is_cut_is_left_out(site):
    site.running(9 * DAY)
    got = ask(site, -30 * DAY, 9 * DAY - 1)
    assert list(got.daily) == [day(n) for n in range(9)] and got.skip == {day(8)}
    cut = ask(site, 2 * DAY + 5, 9 * DAY - 1)
    assert min(cut.daily) == day(2) and cut.skip == {day(2), day(8)}
    assert cut.spans.hits(at(2 * DAY + 4), at(2 * DAY + 5)), "nor are the hours before it quiet ones"
    assert not cut.spans.hits(at(2 * DAY + 5), at(2 * DAY + 6))


def test_today_is_left_out_also_in_its_last_minutes(site):
    site.running(2 * DAY - 0.1)
    got = ask(site, 0, 2 * DAY - 0.1)
    assert max(got.daily) == day(1) and got.skip == {day(1)}


def test_one_restart_costs_no_day_and_twenty_minutes_do(site):
    site.beats(0, DAY + 5, started=True)
    site.beats(DAY + 5.2, 2 * DAY + 5, started=True)
    site.beats(2 * DAY + 5 + 1 / 3, 4 * DAY, started=True)
    site.describe(0)
    site.look(4 * DAY)
    got = ask(site, 0, 4 * DAY - 0.01)
    assert got.skip == {day(2), day(3)}
    assert got.spans.hits(at(DAY + 5), at(DAY + 6)) and not got.spans.hits(at(DAY + 6), at(DAY + 7))


def test_a_forgotten_camera_is_missing_until_it_was_forgotten_and_not_after(site):
    for node in ("n1", "n2"):
        site.beats(0, 8 * DAY if node == "n1" else DAY, node=node, sensor=f"{node}-cam")
        site.describe(0, node=node, sensor=f"{node}-cam")
    site.look(4 * DAY)
    assert ask(site, 0, 7.5 * DAY).skip == {day(n) for n in range(1, 8)}
    Attention(site.core).forget("n2", at(4 * DAY), "ann")
    assert ask(site, 0, 7.5 * DAY).skip == {day(1), day(2), day(3), day(7)}


def test_events_from_before_the_records_are_whole_are_not_counted(site):
    site.running(100 * DAY)
    for d in range(0, 100, 5):  # those of the first days are still there, but others of that time may not be
        site.car(d * DAY + 12)
    got = ask(site, 0, 100 * DAY)
    assert got.coverage.known_from == at(10 * DAY) and min(got.daily) == day(10)
    assert got.skip == {day(100)} and sum(got.daily.values()) == 18 == len(got.events)


def test_the_counts_and_the_coverage_are_of_one_state(tmp_path, monkeypatch):
    path = str(tmp_path / "core.db")
    site = Site(core=CoreService(path, node_rate=0))
    site.beats(0, 5)
    site.describe(0)
    site.look(5)
    real = arrivals_module.coverage

    def then_a_backlog(*args):
        got = real(*args)
        other = Site(core=CoreService(path, node_rate=0, backfill=False))
        other.n = 1000
        other.car(4)
        other.core.close()
        return got

    monkeypatch.setattr(arrivals_module, "coverage", then_a_backlog)
    if site.core.storage.name == "sqlite":
        assert ask(site, 0, 5).events == []
        monkeypatch.undo()
        assert len(ask(site, 0, 5).events) == 1
    site.core.close()


@pytest.mark.parametrize("zone", ["UTC", "America/New_York", "Asia/Kathmandu"])
def test_the_coverage_of_days_weeks_zones_and_hours_adds_up_to_the_period(site, zone):
    tz = ZoneInfo(zone)
    site.beats(0, 6 * DAY)
    site.beats(6 * DAY + 5, 10 * DAY)
    site.describe(0, "Drive")
    site.describe(8 * DAY, "Drive", "Porch")
    site.look(10 * DAY)
    got = ask(site, 1.5 * DAY, 10 * DAY, tz)
    out = coverage_json(got, tz)
    keys = ("length_s", "watched_s", "not_watched_s", "unknown_s", "some_s")
    for parts in (out["days"], out["weeks"]):
        assert {k: sum(p[k] for p in parts.values()) for k in keys} == {k: out[k] for k in keys}
    assert out["days"].keys() == got.daily.keys() and out["not_watched_s"] == 5 * 3600
    assert [p["over"] for p in out["days"].values()].count(False) == 1 and not out["days"][max(got.daily)]["over"]
    assert [p["over"] for p in out["weeks"].values()] == [True, False]
    cells = [cell for row in out["hour_of_week"] for cell in row]
    assert len(cells) == 168 and all(cell.keys() == {"watched_s", "length_s"} for cell in cells)
    assert [sum(cell[k] for cell in cells) for k in ("watched_s", "length_s")] == [out["watched_s"], out["length_s"]]
    assert out["zones"].keys() == {"Drive", "Porch"}
    assert out["zones"]["Drive"]["watched_s"] == out["watched_s"] > out["zones"]["Porch"]["watched_s"] == 2 * DAY * 3600
    assert coverage_json(ask(site, 0, 10 * DAY, viewer_zones=()), UTC)["zones"] is None


def test_a_day_of_25_hours_says_so():
    site, tz = Site(), ZoneInfo("America/New_York")
    first = datetime(2026, 10, 30, tzinfo=tz).astimezone(UTC)
    site.beats(first, first + 5 * D)
    site.describe(first)
    site.look(first + 5 * D)
    out = coverage_json(arrivals(site.core, first, first + 5 * D, tz, None), tz)
    assert out["days"]["2026-11-01"]["length_s"] == 25 * 3600 and out["days"]["2026-11-02"]["length_s"] == DAY * 3600
    assert out["hour_of_week"][6][1] == {"watched_s": 7200, "length_s": 7200}
    site.core.close()


def test_a_viewers_limit_is_rounded_where_it_is_shown_and_not_where_it_cuts_the_counts(site):
    """A new site whose first report came at five past, and an admin who changed how long the audit log is kept."""
    site.beats(20 + 1 / 12, 23)
    site.describe(20 + 1 / 12)
    site.car(20 + 1 / 6)
    site.look(23)
    site.core.set_retention({"audit": 300}, at(22), "ann")
    admin, viewer = ask(site, -DAY, 23), ask(site, -DAY, 23, viewer_zones=())
    assert viewer.coverage.known_from == at(21) and len(viewer.events) == len(admin.events) == 1
    assert viewer.daily == admin.daily == {day(0): 1}
    assert "20:05" not in json.dumps(coverage_json(viewer, UTC)["known_from"])


# -- the routes ---------------------------------------------------------------------------------------------------
@pytest.fixture
def served(tmp_path):
    """A camera with ten weeks of arrivals, an outage of two days a month ago, and one that began this night."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore
    now = datetime.now(UTC)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    out = midnight - 30 * D
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    core = CoreService(db, node_rate=0)
    core.throwaway_data()
    site = Site(core=core)
    first = midnight - 70 * D
    site.beats(first, out)
    site.beats(out + 2 * D, midnight - D)
    site.describe(first, "Drive")
    with core.db:
        for n in range(70):
            when = first + n * D + 12 * H
            if out <= when < out + 2 * D or when > midnight - D:
                continue
            for k in range(3 if n < 55 else 12):
                e = make_event(sensor_id="porch", node_id="n1", event_type="vision.vehicle.entered", when=when + k * M,
                               adapter="a", synthetic=False, metadata={"track_id": f"c{n}-{k}"}).to_dict()
                core.db.execute(core.storage.insert_event_sql, (
                    e["event_id"], (when + k * M).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "n1", "porch", e["event_type"],
                    "normalized", None, "standard", "operational", 0, e["timestamp"], json.dumps(e)))
    site.look(now)
    AuthStore(auth).set_user("op", PW, "operator")
    app = create_app(db, auth, secure_cookie=False)
    client = TestClient(app, base_url="http://localhost")
    client.post("/api/login", json={"username": "op", "password": PW}, headers=HEADER).raise_for_status()
    yield core, now, midnight, lambda path: client.get(path).raise_for_status().json()
    core.close()


def test_the_routes_and_home_assistant_leave_out_the_same_days(served):
    core, now, midnight, get = served
    if datetime.now(UTC).date() != now.date():
        pytest.skip("midnight passed while the test ran")
    lost = [(midnight - n * D).date().isoformat() for n in (30, 29, 1, 0)]
    s, d = get("/api/summary?days=60&tz=UTC"), get("/api/digest?tz=UTC")
    p, a = get("/api/progress?days=60&tz=UTC"), get("/api/attention")["advisories"]
    # the period begins in the middle of a day; just after midnight, less than a gap of that day is missing
    cut = [(now - 60 * D).date().isoformat()] if now - midnight >= timedelta(minutes=15) else []
    assert s["incomplete_days"] == [*cut, *lost], "the days after the last event are named too"
    assert s["weather"]["days_left_out"] == len(s["arrivals_by_day"]) - 1, "without rain no day is compared"
    assert all(s["arrivals_by_day"][day] == 0 for day in lost)
    assert {s["coverage"]["days"][day]["state"] for day in lost} <= {"not_watched", "unknown"}
    assert {x["day"] for x in s["anomalies"] if x["status"] == "suppressed_incomplete_data"} == {*cut, *lost}
    assert p["gap_days"] == 3 + len(cut) and sum(p["complete_days_by_weekday"]) == 61 - 4 - len(cut)
    # nobody watched in the last day: that is no quiet day
    assert d["camera_report_hours"] == 0 and d["lines"][0].startswith("Arrivals: not known for the 24 hours")
    assert d["coverage"]["watched_s"] == 0 and d["coverage"]["until"] == d["window"]["end"]
    assert d["counts"]["incomplete"] == 24 and d["unusual"] == []
    [drift] = [x for x in a if x["cause"] == "baseline_drift"]
    assert "on the 12 days without a gap in the last two weeks 144 arrivals" in drift["text"]
    homeassistant._drift.update(at=None)
    assert homeassistant.drift_for(core, now, UTC)["text"] == drift["text"]


def test_the_typical_values_do_not_learn_from_the_days_of_an_outage(served):
    _, now, midnight, get = served
    base = get("/api/summary?days=60&tz=UTC")["baseline_hour_of_week"]
    for n in (30, 29):
        gone = midnight - n * D
        assert base["outage_hours"]["all"][gone.weekday()][12] >= 1 and base["all"][gone.weekday()][12] >= 3


def test_no_camera_and_no_list_yet_is_not_known_and_not_zero(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    CoreService(db).close()
    AuthStore(auth).set_user("v", PW, "viewer")
    client = TestClient(create_app(db, auth, secure_cookie=False), base_url="http://localhost")
    client.post("/api/login", json={"username": "v", "password": PW}, headers=HEADER).raise_for_status()
    s = client.get("/api/summary").json()
    assert s["arrivals_by_day"] == s["coverage"]["days"] == s["coverage"]["weeks"] == {}
    assert s["coverage"]["state"] == "unknown" and s["coverage"]["some_s"] == 0
    assert client.get("/api/digest").json()["coverage"]["state"] == "unknown"
    assert timedelta(seconds=s["coverage"]["length_s"]) == 35 * D
