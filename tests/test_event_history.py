"""The event history: any past day, filtered, paged without loss or repeats, exported in bounded memory, and nothing in
it for a viewer that only operators may see."""
import csv
import io
import itertools
import json
import re
import shutil
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_analytics import local_midnight
from signalweave_api import app as app_module
from signalweave_api.app import OPERATOR_ONLY, create_app
from signalweave_api.auth import AuthStore
from signalweave_api.cursors import BadCursor, Cursors
from signalweave_api.exporting import cell
from signalweave_core import CoreService, history
from signalweave_core.history import Position, Selection
from signalweave_events import format_ts, make_event

UTC = timezone.utc
PW = "correct horse battery"
H = {"x-signalweave": "1"}
DAY = datetime(2026, 3, 3, tzinfo=UTC)
ALL = Selection("2026-03-03T00:00:00Z", "2026-03-04T00:00:00Z")
STATIC = Path(__file__).resolve().parents[1] / "apps/api/signalweave_api/static"


def ev(when, kind="weather.observation", *, node="porch", sensor=None, zone=None, synthetic=True, eid=None, **meta):
    meta = meta or ({"temp_c": 4.5} if kind == "weather.observation" else {})
    return make_event(sensor_id=sensor or f"{node}-wx", node_id=node, event_type=kind, when=when, adapter="synthetic",
                      synthetic=synthetic, zone=zone, event_id=eid, metadata=meta).to_dict()


def store(core, *events, now=None):
    for e in events:
        at = now or datetime.fromisoformat(e["timestamp"])
        assert core.ingest(json.dumps(e), at) == "accepted", e


def client(db, tmp_path, role="viewer", tz="UTC"):
    auth = str(tmp_path / "auth.db")
    AuthStore(auth).set_user(role, PW, role)
    c = TestClient(create_app(db, auth, secure_cookie=False, tz_name=tz), base_url="http://localhost")
    assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
    return c


def read_all(core, sel, limit, newest_first=False, between=lambda page: None):
    """Every page until there is no more; `between` runs after each page."""
    out, at, pages = [], None, 0
    while True:
        page = history.page(core, sel, limit, newest_first=newest_first, position=at)
        out += page.events
        at, pages = page.position, pages + 1
        between(page)
        if not page.more:
            return out, pages, at
        assert pages < 1000


def ids(events):
    return [e["event_id"] for e in events]


# -- paging

@pytest.mark.parametrize("newest_first", [False, True])
@pytest.mark.parametrize("limit", [1, 2, 3, 7, 100])
def test_paging_returns_each_event_once_in_order_with_equal_timestamps(limit, newest_first):
    core = CoreService()
    # five instants, six events each, two nodes using the same event ids
    made = [ev(DAY + timedelta(hours=h), node=n, eid=f"event-{h}-{i}") for h in (9, 3, 7, 1, 5) for i in range(3)
            for n in ("porch", "yard")]
    store(core, *made, now=DAY + timedelta(days=1))
    want = sorted(range(len(made)), key=lambda i: (made[i]["timestamp"], i), reverse=newest_first)
    got, pages, _ = read_all(core, ALL, limit, newest_first)
    assert [(e["node_id"], e["event_id"]) for e in got] == [(made[i]["node_id"], made[i]["event_id"]) for i in want]
    assert pages == -(-len(made) // limit)
    assert history.page(core, ALL, limit).total == len(made)


@pytest.mark.parametrize("newest_first", [False, True])
def test_events_that_arrive_between_two_pages_are_returned_once_and_marked_late(newest_first):
    core = CoreService()
    now = DAY + timedelta(days=1)
    # pairs of equal times
    first = [ev(DAY + timedelta(hours=1, minutes=m // 2), eid=f"first-{m:03d}") for m in range(20)]
    store(core, *first, now=now)
    # behind the reader, at the very time the reader stands on, ahead of the reader, and outside the day
    waves = [[ev(DAY, eid="late-behind"), ev(DAY + timedelta(hours=1, minutes=1), eid="late-level"),
              ev(DAY + timedelta(hours=2), eid="late-ahead"), ev(DAY - timedelta(hours=1), eid="other-day")],
             [ev(DAY + timedelta(minutes=5), eid="later-still")]]
    seen_late = []

    def between(page):
        if page.late:
            seen_late.extend(ids(page.events))
        if waves:
            store(core, *waves.pop(0), now=now)

    got, _, at = read_all(core, ALL, 4, newest_first, between)
    late = ["late-behind", "later-still", "late-level", "late-ahead"]
    order = -1 if newest_first else 1
    assert ids(got)[:20] == ids(sorted(first, key=lambda e: (e["timestamp"], e["event_id"])))[::order]  # undisturbed
    assert ids(got)[20:] == late[::order] and sorted(seen_late) == sorted(late)
    # the end is not final: the same place finds what comes after it, once
    store(core, ev(DAY + timedelta(minutes=1), eid="after-the-end"), now=now)
    page = history.page(core, ALL, 4, position=at)
    assert ids(page.events) == ["after-the-end"] and page.late and not page.more
    page = history.page(core, ALL, 4, position=page.position)
    assert page.events == [] and not page.more


def test_one_event_that_arrives_before_the_last_page_is_announced():
    core = CoreService()
    store(core, *[ev(DAY, eid=f"event-{i:03d}") for i in range(3)])
    page = history.page(core, ALL, 2)
    store(core, ev(DAY, eid="late-one"))
    page = history.page(core, ALL, 2, position=page.position)
    assert ids(page.events) == ["event-002"] and page.more and not page.late
    page = history.page(core, ALL, 2, position=page.position)
    assert ids(page.events) == ["late-one"] and page.late and not page.more


def test_an_export_loses_nothing_where_a_batch_ends_between_equal_times():
    core = CoreService()
    store(core, *[ev(DAY, eid=f"event-{i:03d}") for i in range(7)])
    batches = [ids(b) for b in history.batches(core, ALL, 3)]
    assert batches == [[f"event-{i:03d}" for i in part] for part in ((0, 1, 2), (3, 4, 5), (6,))]


def test_a_list_opened_on_an_empty_day_finds_what_arrives_later():
    core = CoreService()
    page = history.page(core, ALL, 5)
    assert page.events == [] and page.total == 0 and not page.more and not page.late
    store(core, ev(DAY, eid="the-first"))
    page = history.page(core, ALL, 5, position=page.position)
    assert ids(page.events) == ["the-first"] and page.late


def test_the_range_includes_its_start_and_not_its_end():
    core = CoreService()
    us = timedelta(microseconds=1)
    store(core, *[ev(t, eid=n) for t, n in ((DAY - us, "just-before"), (DAY, "first-one"),
                                             (DAY + timedelta(days=1) - us, "last-one"),
                                             (DAY + timedelta(days=1), "next-day"))], now=DAY + timedelta(days=2))
    assert ids(read_all(core, ALL, 10)[0]) == ["first-one", "last-one"]


def test_every_filter_narrows_and_they_combine():
    core = CoreService()
    a = ev(DAY, "vision.vehicle.entered", node="porch", sensor="porch-cam", zone="Drive", eid="event-aa", track_id="t1")
    b = ev(DAY, "vision.vehicle.exited", node="porch", sensor="porch-cam", zone="Street", eid="event-bb", track_id="t1")
    c = ev(DAY, "vision.vehicle.entered", node="yard", sensor="yard-cam", zone="Drive", eid="event-cc", track_id="t2",
           synthetic=False)
    store(core, a, b, c)

    def got(**kw):
        return ids(read_all(core, Selection(ALL.since, ALL.until, **kw), 10)[0])

    assert got() == ["event-aa", "event-bb", "event-cc"]
    assert got(event_type="vision.vehicle.entered") == ["event-aa", "event-cc"]
    assert got(event_type="vision.") == []  # a name, not a prefix
    assert got(node="porch") == ["event-aa", "event-bb"] and got(sensor="yard-cam") == ["event-cc"]
    assert got(zone="Drive") == ["event-aa", "event-cc"] and got(zone="drive") == []
    assert got(synthetic=False) == ["event-cc"] and got(synthetic=True) == ["event-aa", "event-bb"]
    assert got(zone="Drive", node="porch") == ["event-aa"] and got(zone="Street", node="yard") == []
    assert got(exclude=("vision.vehicle.ex",)) == ["event-aa", "event-cc"]
    assert history.choices(core, ALL) == {
        "types": [{"name": "vision.vehicle.entered", "count": 2}, {"name": "vision.vehicle.exited", "count": 1}],
        "zones": ["Drive", "Street"], "nodes": ["porch", "yard"], "sensors": ["porch-cam", "yard-cam"]}


MANY = (*OPERATOR_ONLY, *(f"more.{n}" for n in range(6)))  # there will be more of them
COMBOS = [dict(zip(("event_type", "node", "sensor", "zone", "synthetic", "exclude"), values, strict=True))
          for values in itertools.product((None, "weather.observation", "node.status", "sensor.health"),
                                          (None, "porch"), (None, "porch-cam"), (None, "Drive"), (None, True),
                                          ((), OPERATOR_ONLY, MANY))]


@pytest.mark.sqlite_only("reads SQLite's query plan")
def test_every_filter_reads_in_order_from_an_index_that_ends_in_the_time():
    core = CoreService()
    store(core, ev(DAY))
    seen, queries = [], []
    core.db.set_trace_callback(seen.append)
    for kw in COMBOS:
        sel = Selection(ALL.since, ALL.until, **kw)
        index = ("ix_events_sensor_ts" if sel.node and sel.sensor else "ix_events_type_ts" if sel.event_type
                 else "ix_events_ts")
        seen.clear()
        for newest_first in (False, True):
            history.page(core, sel, 10, newest_first=newest_first)
            history.page(core, sel, 10, newest_first=newest_first, position=Position(0, 5, sel.where()[1][0], 1))
        history.choices(core, sel)
        list(history.batches(core, sel))
        mine = [(q, index) for q in seen if q.startswith("SELECT")]
        assert len(mine) >= 8, kw
        # one row by its number
        mine = [(q, i) for q, i in mine if not re.search(r"AND rowid=\d+$", q) and " WHERE node_id=" not in q[:80]]
        queries += mine
    core.db.set_trace_callback(None)
    for q, index in queries:
        plan = " / ".join(r[3] for r in core.db.execute("EXPLAIN QUERY PLAN " + q))
        # both ends of the time range bound the index: a node's or a type's other days are not read
        assert re.match(r"SEARCH events USING (COVERING )?INDEX " + index
                        + r"(_syn)? \(([a-z_]+=\? AND )*ts>\? AND ts<\?\)", plan), (q, plan)
        assert "SCAN" not in plan, (q, plan)
        if "ORDER BY" in q:
            assert "TEMP B-TREE" not in plan, (q, plan)  # the index gives the order: a page reads only its rows


def steps(core, work):
    """How much SQLite works for `work()`, in units of 100 steps of its machine: unlike seconds, the same on a busy
    host."""
    n = [0]

    def tick():
        n[0] += 1
    core.db.set_progress_handler(tick, 100)
    try:
        work()
    finally:
        core.db.set_progress_handler(None, 0)
    return n[0]


@pytest.fixture(scope="module")
def forty_days():
    """600 events a day for 40 days from one node with three sensors, written straight into the table."""
    core = CoreService()
    core.throwaway_data()
    e = ev(DAY, eid="placeholder-id")
    rows = []
    for i in range(40 * 600):
        t = DAY + timedelta(seconds=144 * i)
        body = json.dumps({**e, "event_id": f"many-{i:06d}", "timestamp": format_ts(t)})
        rows.append((f"many-{i:06d}", f"{t:%Y-%m-%dT%H:%M:%S}.000000Z", "porch", f"porch-{i % 3}", e["event_type"],
                     e["stage"], "Drive", "standard", "operational", 1, format_ts(t), body))
    with core.db:
        core.db.executemany(core.storage.insert_event_sql, rows)
    return core


@pytest.mark.sqlite_only("counts SQLite's steps")
@pytest.mark.parametrize("newest_first", [False, True])
@pytest.mark.parametrize("kw", [{"node": "porch"}, {"node": "porch", "sensor": "porch-1"}, {"sensor": "porch-1"},
                                {"zone": "Drive"}, {"node": "porch", "event_type": "weather.observation"}])
def test_a_filtered_day_costs_no_more_than_the_day_whatever_else_is_stored(forty_days, kw, newest_first):
    day = DAY + timedelta(days=20)
    since, until = format_ts(day), format_ts(day + timedelta(days=1))

    def read(**kw):
        page = history.page(forty_days, Selection(since, until, **kw), 50, newest_first=newest_first)
        assert len(page.events) == 50
    plain, filtered = steps(forty_days, read), steps(forty_days, lambda: read(**kw))
    assert filtered < 3 * plain, (plain, filtered)


@pytest.mark.sqlite_only("counts SQLite's steps")
@pytest.mark.parametrize("kw", [{}, {"node": "porch"}, {"node": "porch", "sensor": "porch-1"}])
def test_a_long_export_costs_as_much_per_event_as_a_short_one(forty_days, kw):
    def export(days):
        sel = Selection(format_ts(DAY), format_ts(DAY + timedelta(days=days)), **kw)
        rows = sum(len(b) for b in history.batches(forty_days, sel, 50))
        assert rows == days * 600 // (3 if "sensor" in kw else 1)
    short, long = steps(forty_days, lambda: export(5)), steps(forty_days, lambda: export(40))
    assert long < 8 * 1.5 * short, (short, long)


@pytest.mark.sqlite_only("counts SQLite's steps")
@pytest.mark.parametrize("newest_first", [False, True])
def test_a_page_deep_in_a_list_costs_no_more_than_an_early_one(forty_days, newest_first):
    sel = Selection(format_ts(DAY), format_ts(DAY + timedelta(days=40)))
    pages, at, more = [], None, True
    while more:
        def read():
            nonlocal at, more
            page = history.page(forty_days, sel, 1000, newest_first=newest_first, position=at)
            at, more = page.position, page.more
        pages.append(steps(forty_days, read))
    assert len(pages) == 24  # the first also counts the list, the last looks for later arrivals
    assert max(pages[2:-1]) < 1.5 * pages[1], pages


# -- days

def test_the_days_the_clocks_change_have_23_and_25_hours(tmp_path):
    db = str(tmp_path / "core.db")
    core = CoreService(db)
    berlin = ZoneInfo("Europe/Berlin")
    for day, hours in ((date(2026, 3, 29), 23), (date(2026, 10, 25), 25)):
        start = local_midnight(day, berlin)
        # one event every half hour from two hours before the day to two hours after it
        made = [ev(start + timedelta(minutes=30 * i), eid=f"{day}-{i:+04d}".replace("+", "p").replace("-", "m"))
                for i in range(-4, 2 * hours + 4)]
        store(core, *made, now=start + timedelta(days=3))
    core.close()
    c = client(db, tmp_path, tz="Europe/Berlin")
    for day, hours, since, until in (("2026-03-29", 23, "2026-03-28T23:00:00Z", "2026-03-29T22:00:00Z"),
                                     ("2026-10-25", 25, "2026-10-24T22:00:00Z", "2026-10-25T23:00:00Z")):
        got = c.get(f"/api/history?day={day}&limit=1000").json()
        assert (got["since"], got["until"], got["timezone"]) == (since, until, "Europe/Berlin")
        local = [datetime.fromisoformat(e["timestamp"]).astimezone(berlin) for e in got["events"]]
        assert len(local) == 2 * hours == got["total"] and {t.date().isoformat() for t in local} == {day}
        assert c.get(f"/api/range?since={day}").json() == {
            "timezone": "Europe/Berlin", "since": since, "until": None}
    walls = [t.strftime("%H:%M") for t in local]
    assert walls.count("02:30") == 2 and walls.count("03:30") == 1  # both passes of the repeated hour are there


@pytest.mark.parametrize("tz, since", [("America/Los_Angeles", "2026-03-03T08:00:00Z"),
                                       ("Asia/Kolkata", "2026-03-02T18:30:00Z"),
                                       ("Pacific/Kiritimati", "2026-03-02T10:00:00Z")])
def test_a_day_starts_at_local_midnight_not_at_midnight_utc(tmp_path, tz, since):
    db = str(tmp_path / "core.db")
    core = CoreService(db)
    start = datetime.fromisoformat(since)
    store(core, ev(start - timedelta(seconds=1), eid="day-before"), ev(start, eid="first-second"),
          ev(start + timedelta(hours=23, minutes=59), eid="last-minute"),
          ev(start + timedelta(days=1), eid="day-after"),
          now=start + timedelta(days=2))
    core.close()
    c = client(db, tmp_path, tz=tz)
    assert ids(c.get("/api/history?day=2026-03-03").json()["events"]) == ["first-second", "last-minute"]
    assert c.get("/api/history/choices?day=2026-03-03").json()["types"] == [{"name": "weather.observation", "count": 2}]
    utc = c.get("/api/history?day=2026-03-03&tz=UTC").json()
    assert utc["since"] == "2026-03-03T00:00:00Z" and utc["timezone"] == "UTC"
    same = c.get("/api/history", params={"since": since, "until": format_ts(start + timedelta(days=1))}).json()
    assert ids(same["events"]) == ["first-second", "last-minute"]


@pytest.mark.parametrize("tz, first, days", [
    ("America/St_Johns", "2009-10-30", 5),   # 00:01 back to 23:01 of the day before
    ("America/St_Johns", "2009-03-06", 5),   # 00:01 on to 01:01
    ("America/Toronto", "1919-03-29", 4),    # 23:30 on to 00:30: midnight is inside the gap
    ("America/Santiago", "2026-04-03", 4),   # 24:00 back to 23:00
    ("America/Santiago", "2026-09-04", 4),   # 00:00 on to 01:00
    ("America/Havana", "2026-10-30", 4),     # 01:00 back to 00:00: midnight twice, on one date
    ("Pacific/Apia", "2011-12-28", 5),       # the 30th does not exist
    ("Pacific/Kwajalein", "1969-09-29", 4),  # the 30th comes twice
    ("Europe/Berlin", "2026-10-24", 3), ("UTC", "2026-03-02", 3)])
def test_a_day_holds_no_instant_of_another_date_and_leaves_out_only_what_no_range_can_hold(tz, first, days):
    z, first = ZoneInfo(tz), date.fromisoformat(first)
    start = datetime(first.year, first.month, first.day, tzinfo=UTC) - timedelta(days=1)
    stamps = [start + timedelta(seconds=30 * i) for i in range(2880 * (days + 2))]
    by_day = {}
    for t in stamps:
        by_day.setdefault(t.astimezone(z).date(), []).append(t)
    left_out = 0
    for day in (first + timedelta(i) for i in range(days)):
        since, until = local_midnight(day, z), local_midnight(day + timedelta(1), z, until=True)
        inside, of_day = [t for t in stamps if since <= t < until], by_day.get(day, [])
        assert set(inside) <= set(of_day), day
        # the longest run without another date in it
        runs = [[]]
        for t in of_day:
            if runs[-1] and t - runs[-1][-1] > timedelta(seconds=30):
                runs.append([])
            runs[-1].append(t)
        assert inside == max(runs, key=len), day
        left_out += len(of_day) - len(inside)
    # one minute of the 1st and 59 minutes of the 31st, in steps of 30 s
    assert left_out == (120 if (tz, first.month) == ("America/St_Johns", 10) else 0)


def test_deleting_a_day_whose_midnight_came_twice_takes_nothing_of_the_day_before(tmp_path):
    """St. John's on 1 November 2009: at 00:01 the clocks went back to 23:01 of 31 October."""
    db, tz = str(tmp_path / "core.db"), "America/St_Johns"
    core = CoreService(db)
    made = {"before": "02:00", "first-pass": "02:30", "day-before-again": "03:00", "second-pass": "03:30"}
    store(core, *[ev(datetime.fromisoformat(f"2009-11-01T{at}:00+00:00"), eid=f"the-{name}")
                  for name, at in made.items()], now=datetime(2009, 11, 2, tzinfo=UTC))
    core.close()
    a = client(db, tmp_path, "admin", tz=tz)
    span = a.get("/api/range?since=2009-11-01&until=2009-11-02").json()
    assert (span["since"], span["until"]) == ("2009-11-01T03:30:00Z", "2009-11-02T03:30:00Z")
    assert a.get("/api/range?since=2009-10-31&until=2009-11-01").json()["until"] == "2009-11-01T02:30:00Z"
    both = a.get("/api/range?since=2009-10-31&until=2009-11-02").json()  # a range over both holds the mixed hour
    assert both == {"timezone": tz, "since": "2009-10-31T02:30:00Z", "until": "2009-11-02T03:30:00Z"}
    for day, want in (("2009-10-31", ["the-before"]), ("2009-11-01", ["the-second-pass"])):
        listed = a.get(f"/api/history?day={day}").json()
        assert ids(listed["events"]) == want and listed["total"] == 1
        assert ids(map(json.loads, a.get(f"/api/export?day={day}").text.splitlines())) == want
    span = {k: span[k] for k in ("since", "until")}
    # the events were received a day later, by which Forget would match them too: so only the deletion by event time
    out = a.post("/api/delete", json={**span, "confirm": "delete"}, headers=H).json()
    assert out == {"removed": 1}
    left = a.get("/api/history", params={"since": both["since"], "until": both["until"]}).json()["events"]
    assert ids(left) == ["the-before", "the-first-pass", "the-day-before-again"]


def test_days_and_ranges_that_make_no_sense_are_refused(tmp_path):
    c = client(str(tmp_path / "core.db"), tmp_path)
    day = "day=2026-03-03"
    for q in ("", "day=2026-02-30", "day=0000-01-01", "day=9999-12-31", "day=26-1-1",
              f"{day}&since=2026-01-01T00:00:00Z", "since=2026-01-01T00:00:00Z", "since=x&until=y",
              f"{day}&tz=No/Where", f"{day}&order=up", f"{day}&source=both", f"{day}&limit=1001", f"{day}&zone=%00",
              f"{day}&cursor=x", f"{day}&cursor=" + "A" * 143):
        assert c.get(f"/api/history?{q}").status_code == 422, q
    assert c.get("/api/range?since=2026-02-30").status_code == 422
    assert c.get("/api/range").json() == {"timezone": "UTC", "since": None, "until": None}


# -- roles

def secret_store(db):
    """Two visible events with thirty between them that only operators may see, from sensors and a node that send
    nothing else, and a coordinate."""
    core = CoreService(db)
    store(core, ev(DAY + timedelta(hours=1), "gps.fix", sensor="porch-gps", eid="visible-1", fix="3d", lat=51.5,
                   lon=-0.1, moving=True))
    for i in range(10):
        t = DAY + timedelta(hours=2, minutes=i)
        store(core, ev(t, "presence.enrolled_device", sensor="porch-home", eid=f"hidden-a{i}", present=True,
                       enrollment_ref="tablet"),
              ev(t, "sensor.zones", sensor="porch-cam", zone="Secret gate", eid=f"hidden-b{i}",
                 polygon=[0, 0, 1, 0, 1, 1]),
              ev(t, "node.status", node="attic", sensor="attic-supervisor", eid=f"hidden-c{i}", remote_settings=False,
                 commands_refused=0))
    store(core, ev(DAY + timedelta(hours=3), eid="visible-2"),
          ev(DAY + timedelta(hours=4), "audit.privacy_drop", eid="visible-3", reason="identifier_blocked",
             dropped_event_type="presence.enrolled_device"))
    core.close()


def test_a_viewer_gets_nothing_of_what_only_operators_may_see(tmp_path):
    db = str(tmp_path / "core.db")
    secret_store(db)
    v, o = client(db, tmp_path), client(db, tmp_path, "operator")
    q = "/api/history?day=2026-03-03"
    seen, full = v.get(q).json(), o.get(q).json()
    assert full["total"] == 33 and seen["total"] == 3
    assert ids(seen["events"]) == ["visible-1", "visible-2", "visible-3"]
    text = json.dumps(seen) + v.get("/api/history/choices?day=2026-03-03").text
    for secret in ("presence", "sensor.zones", "node.status", "Secret gate", "attic", "porch-home", "tablet", '"lat"',
                   '"lon"', "51.5", '"moving"'):
        assert secret not in text, secret
        assert secret in json.dumps(full), secret  # the test would notice if the store did not have it
    choices = v.get("/api/history/choices?day=2026-03-03").json()
    assert sum(t["count"] for t in choices["types"]) == 3 and choices["zones"] == [] and choices["nodes"] == ["porch"]
    # each filter that would single out something hidden answers exactly as for a thing that does not exist
    nothing = {**v.get(q + "&type=no.such").json(), "next": None}
    assert nothing["total"] == 0
    for f in ("type=presence.enrolled_device", "type=sensor.zones", "type=node.status", "zone=Secret%20gate",
              "node=attic", "sensor=porch-home", "type=node.status&node=attic&order=desc"):
        got = v.get(f"{q}&{f}").json()
        assert {**got, "next": None} == nothing, f
        assert o.get(f"{q}&{f}").json()["total"] == 10, f


def test_a_cursor_says_nothing_and_works_only_where_it_was_made(tmp_path):
    db = str(tmp_path / "core.db")
    secret_store(db)
    v, o = client(db, tmp_path), client(db, tmp_path, "operator")
    q = "/api/history?day=2026-03-03&limit=1"
    one = v.get(q).json()
    again = v.get(q).json()
    assert one["more"] and one["next"] != again["next"]  # the same place looks different each time
    two = v.get(f"{q}&cursor={one['next']}").json()
    assert ids(two["events"]) == ["visible-2"] and two["total"] is None
    assert len(two["next"]) == len(one["next"])  # no digit count to read off
    mine = o.get(q).json()["next"]
    for bad in (f"{q}&cursor={mine}", f"{q}&cursor={one['next'][:-4]}AAAA", f"{q}&zone=x&cursor={one['next']}",
                f"{q}&order=desc&cursor={one['next']}", f"/api/history?day=2026-03-04&limit=1&cursor={one['next']}"):
        r = v.get(bad)
        assert r.status_code == 422 and "load it again" in r.text, bad
    # a new process has a new key: the list must be loaded again, not continued wrongly
    assert client(db, tmp_path).get(f"{q}&cursor={one['next']}").status_code == 422


def test_cursors_round_trip_and_refuse_every_changed_byte():
    c = Cursors()
    ts = "2026-03-03T00:00:00.000000Z"
    for at in (Position(), Position(5), Position(2**40, 2**41, ts, 7), Position(0, 0)):
        token = c.seal(at, "ctx")
        assert c.open(token, "ctx") == at
        with pytest.raises(BadCursor):
            c.open(token, "other")
    for i in range(len(token)):
        changed = token[:i] + ("A" if token[i] != "A" else "B") + token[i + 1:]
        if i == len(token) - 1:
            continue  # the last letter carries spare bits
        with pytest.raises(BadCursor):
            c.open(changed, "ctx")
    for junk in ("", "=", "é", "A" * 400, "!!!!"):
        with pytest.raises(BadCursor):
            c.open(junk, "ctx")


# -- export

def exports(db):
    core = CoreService(db)
    try:
        assert core.verify_audit()
        return [(k, d) for _, k, d in core.audit_log() if k.startswith("data.export")]
    finally:
        core.close()


def test_export_of_a_selection_as_jsonl_and_csv_is_audited_with_its_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "BATCH", 4)
    monkeypatch.setattr(history.batches, "__defaults__", (4,))  # several batches
    db = str(tmp_path / "core.db")
    core = CoreService(db)
    store(core, *[ev(DAY + timedelta(hours=1, minutes=i // 2), "vision.vehicle.entered", eid=f"event-{i:03d}",
                     zone="Drive" if i % 2 else "Street", track_id=f"t{i}", color="red") for i in range(20)],
          ev(DAY, eid="something-else"))
    core.close()
    a = client(db, tmp_path, "admin", tz="Europe/Berlin")
    q = "day=2026-03-03&type=vision.vehicle.entered&zone=Drive"
    r = a.get(f"/api/export?{q}")
    lines = [json.loads(x) for x in r.text.splitlines()]
    assert ids(lines) == [f"event-{i:03d}" for i in range(1, 20, 2)]
    assert lines == a.get(f"/api/history?{q}").json()["events"]
    r = a.get(f"/api/export?{q}&format=csv")
    assert r.headers["content-type"].startswith("text/csv") and "signalweave.csv" in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0] == ["time_utc", "time_local", "event_type", "node_id", "sensor_id", "zone", "data", "confidence",
                       "metadata"]
    assert len(rows) == 11 and rows[1][:7] == ["2026-03-03T01:00:00Z", "2026-03-03 02:00:00+01:00",
                                              "vision.vehicle.entered", "porch", "porch-wx", "Drive", "simulated"]
    assert json.loads(rows[1][8]) == {"track_id": "t1", "color": "red"}
    what = {"by": "admin", "since": "2026-03-02T23:00:00Z", "until": "2026-03-03T23:00:00Z", "zone": "Drive",
            "type": "vision.vehicle.entered"}
    assert exports(db) == [
        ("data.export_started", {**what, "format": "jsonl"}),
        ("data.exported", {**what, "format": "jsonl", "rows": 10, "complete": True}),
        ("data.export_started", {**what, "format": "csv"}),
        ("data.exported", {**what, "format": "csv", "rows": 10, "complete": True})]
    # nothing to export: a table with a head and no rows, and a record that says 0
    assert a.get("/api/export?day=2026-03-05&format=csv").text.count("\n") == 1
    assert a.get("/api/export?day=2026-03-05").text == ""
    assert exports(db)[-1][1]["rows"] == 0
    for role in ("viewer", "operator"):
        assert client(db, tmp_path, role).get(f"/api/export?{q}").status_code == 403


def test_the_audit_log_does_not_repeat_what_was_typed_as_a_type_or_an_identifier(tmp_path):
    db = str(tmp_path / "core.db")
    a = client(db, tmp_path, "admin")
    assert a.get("/api/export?day=2026-03-03&type=secret-words&sensor=aa:bb:cc:dd:ee:ff").status_code == 200
    assert "secret-words" not in json.dumps(exports(db)) and "aa:bb" not in json.dumps(exports(db))
    assert exports(db)[0][1]["type"] is True and exports(db)[0][1]["sensor"] is True


def test_the_audit_log_keeps_a_filter_only_if_it_is_a_name_of_this_install(tmp_path):
    """The boxes take any text, a number plate for one, and an audit record outlives every deletion."""
    db = str(tmp_path / "core.db")
    core = CoreService(db)
    store(core, ev(DAY, zone="Drive"), ev(DAY - timedelta(days=9), "sensor.zones", sensor="cam", zone="Yard",
                                          polygon=[0, 0, 1, 0, 1, 1]))
    core.close()
    a = client(db, tmp_path, "admin")

    def recorded(**q):
        assert a.get("/api/export", params={"day": "2026-03-03", **q}).status_code == 200
        started, done = exports(db)[-2:]
        assert {**started[1], "rows": 0, "complete": True} == {**done[1], "rows": 0}
        return {k: done[1].get(k) for k in q}

    known = {"node": "porch", "sensor": "porch-wx", "zone": "Drive"}
    assert recorded(**known) == known
    assert recorded(zone="Yard") == {"zone": "Yard"}  # a camera reported it, though nothing happened there that day
    for name in known:
        assert recorded(**{name: "SW-TEST-1"}) == {name: True}
        assert recorded(**{**known, name: "SW-TEST-1"}) == {**known, name: True}
    assert "SW-TEST" not in json.dumps(exports(db))


@pytest.mark.parametrize("bad", ["=1+1", "+1", "-1", "@SUM(A1)", "\tplain", "\rplain", "\t=1",
                                 "\r=1", "  =1", "\n=1", "\uff1d1", "-2+3"])
def test_cells_a_spreadsheet_could_run_are_text(bad):
    assert cell(bad) == "'" + bad


def test_ordinary_cells_are_left_alone():
    for good in ("Drive", "porch-wx", "2026-03-03T00:00:00Z", '{"a":-1}', "", None, -1.5, 3):
        assert cell(good) == good and type(cell(good)) is type(good)


def test_a_formula_in_a_stored_name_is_neutralised_in_the_file(tmp_path):
    db = str(tmp_path / "core.db")
    core = CoreService(db)
    bad = '=HYPERLINK("http://x","y")'  # ingest refuses such a zone; an older or lab store may hold one
    e = ev(DAY, eid="formula-1", sensor="-2-3")
    store(core, e)
    with core.db:
        core.db.execute("UPDATE events SET zone=?, body=?", (bad, json.dumps({**e, "zone": bad})))
    core.close()
    text = client(db, tmp_path, "admin").get("/api/export?day=2026-03-03&format=csv").text
    row = list(csv.reader(io.StringIO(text)))[1]
    assert row[5] == "'" + bad and row[4] == "'-2-3"


def test_a_reader_between_pages_holds_nothing_open(tmp_path):
    """A delete scrubs the journal, which needs every reader to be done: a half-read export must not be in its way."""
    db = str(tmp_path / "core.db")
    core, reader = CoreService(db), CoreService(db, backfill=False)
    store(core, *[ev(DAY + timedelta(minutes=i), eid=f"event-{i:03d}") for i in range(20)])
    batches = history.batches(reader, ALL, 5)
    assert len(next(batches)) == 5
    if core.storage.name == "sqlite":
        assert core.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0  # not busy
    assert core.delete_events(DAY + timedelta(days=1), "me", since=format_ts(DAY + timedelta(minutes=10)),
                              until=ALL.until) == 10
    assert [e["event_id"] for e in next(batches)] == [f"event-{i:03d}" for i in range(5, 10)]
    with pytest.raises(history.EventsDeleted):  # ten of them were never read
        next(batches)


@pytest.mark.parametrize("above", [4_000_000_000, 2**62])  # its square, and the sum of two, do not fit in 64 bits
def test_a_whole_export_of_events_with_very_high_arrival_numbers_is_not_called_broken(tmp_path, above):
    core = CoreService(str(tmp_path / "core.db"))
    store(core, *[ev(DAY + timedelta(minutes=i), eid=f"event-{i:03d}") for i in range(4)])
    with core.db:
        core.db.execute("UPDATE events SET rowid = rowid + ?", (above,))
    assert [len(b) for b in history.batches(core, ALL, 3)] == [3, 1]


@pytest.mark.parametrize("how", ["unread", "replaced", "swept", "read", "late"])
def test_an_export_that_lost_unread_events_to_a_deletion_does_not_end_as_a_whole_one(tmp_path, how):
    db = str(tmp_path / "core.db")
    core, reader = CoreService(db), CoreService(db, backfill=False)
    store(core, *[ev(DAY + timedelta(minutes=i), eid=f"event-{i:03d}") for i in range(6)])
    batches = history.batches(reader, ALL, 2)
    assert len(next(batches)) == 2
    if how in ("unread", "replaced"):
        assert core.delete_events(DAY, "me", since=format_ts(DAY + timedelta(minutes=2)), until=ALL.until) == 4
    if how == "swept":
        core.apply_retention(DAY + timedelta(days=90, minutes=4))
    if how == "read":
        assert core.delete_events(DAY, "me", since=ALL.since, until=format_ts(DAY + timedelta(minutes=2))) == 2
    if how in ("replaced", "late"):  # SQLite gives these the numbers of the deleted ones: the count is right again
        store(core, *[ev(DAY + timedelta(minutes=30 + i), eid=f"later-{i:03d}") for i in range(4)],
              now=DAY + timedelta(hours=1))
    if how in ("read", "late"):  # nothing was lost
        assert [i for b in batches for i in ids(b)] == [f"event-{i:03d}" for i in range(2, 6)]
    else:
        with pytest.raises(history.EventsDeleted):
            list(batches)
    core.close()
    reader.close()


def test_an_export_with_a_deletion_in_it_breaks_off_and_is_recorded_as_incomplete(tmp_path, monkeypatch):
    monkeypatch.setattr(history.batches, "__defaults__", (1,))
    db = str(tmp_path / "core.db")
    core = CoreService(db, check_same_thread=False)
    store(core, *[ev(DAY + timedelta(minutes=i), eid=f"event-{i:03d}") for i in range(3)])
    a, read, calls = client(db, tmp_path, "admin"), history._read, []

    def delete_before(call):
        def reading(*args):
            calls.append(1)
            if len(calls) == call:
                core.delete_events(DAY, "me", since=ALL.since, until=ALL.until)
            return read(*args)
        calls.clear()
        monkeypatch.setattr(history, "_read", reading)

    delete_before(2)  # the first event has left
    with pytest.raises(history.EventsDeleted):
        a.get("/api/export?day=2026-03-03")
    assert [(k, d.get("rows"), d.get("complete")) for k, d in exports(db)] == [
        ("data.export_started", None, None), ("data.exported", 1, False)]
    store(core, ev(DAY, eid="event-new"))
    delete_before(1)
    r = a.get("/api/export?day=2026-03-03")
    assert r.status_code == 409 and "export again" in r.json()["detail"] and len(exports(db)) == 2
    core.close()


# -- the browser's half: times and addresses

@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_places_js():
    subprocess.run(["node", "-e", (STATIC / "places.js").read_text() + """
const assert = require("node:assert/strict");
assert.equal(timeIn("2026-10-25T00:30:00Z", "Europe/Berlin"), "2026-10-25 02:30:00+02:00");
assert.equal(timeIn("2026-10-25T01:30:00.123456Z", "Europe/Berlin"), "2026-10-25 02:30:00+01:00");
assert.equal(timeIn("2026-01-01T00:00:00Z", "Europe/London"), "2026-01-01 00:00:00+00:00");
assert.equal(timeIn("2026-01-01T18:40:00Z", "Asia/Kolkata"), "2026-01-02 00:10:00+05:30");
assert.equal(timeIn("2026-01-01T00:00:00Z", "UTC"), "2026-01-01 00:00:00Z");
assert.equal(timeIn("2026-01-01T00:00:00Z", "No/Where"), "2026-01-01 00:00:00Z");
assert.equal(timeIn("never", "UTC"), "never");
assert.equal(dayIn("2026-01-01T23:30:00Z", "Europe/Berlin"), "2026-01-02");
assert.equal(addDays("2026-03-28", 1), "2026-03-29");
assert.equal(addDays("2026-01-01", -1), "2025-12-31");
assert.ok(realDay("2028-02-29") && !realDay("2026-02-29") && !realDay("x") && !realDay("2026-1-1"));
assert.equal(timesIn("Until 2026-01-01T04:00Z.", "Europe/Berlin"), "Until 2026-01-01 05:00:00+01:00.");
assert.equal(timesIn("Until 2026-01-01T04:00Z.", "UTC"), "Until 2026-01-01T04:00Z.");
const views = ["Overview", "History", "Admin"];
const chosen = { day: "2026-03-03", zone: "Back gate & yard", type: "gps.fix", order: "desc", source: "real" };
for (const utc of [false, true]) {
  const back = placeOf(addressOf("History", chosen, utc), views);
  assert.deepEqual({ ...back, chosen: { ...back.chosen } }, { view: "History", chosen, utc });
}
assert.equal(addressOf("Admin", chosen, false), "#/admin");
assert.equal(placeOf("", views), null);
assert.equal(placeOf("#/nowhere", views), null);
assert.equal(placeOf("#/__proto__", views), null);
const bad = "#/history?day=2026-02-30&order=up&source=x&zone=a%00b&node=" + "x".repeat(129);
assert.deepEqual(placeOf(bad, views).chosen, {});
assert.deepEqual(placeOf("#/admin?day=2026-03-03", views).chosen, {});
"""], check=True, timeout=60)


def test_the_page_never_writes_markup():
    for name in ("app.js", "places.js", "alerts.js", "mail.js", "names.js"):
        text = (STATIC / name).read_text()
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "DOMParser"):
            assert bad not in text, (name, bad)


def test_nothing_reaches_export_or_history_without_a_session(tmp_path):
    c = client(str(tmp_path / "core.db"), tmp_path)
    c.cookies.clear()
    for path in ("/api/history", "/api/history/choices", "/api/export", "/api/range"):
        assert c.get(f"{path}?day=2026-03-03").status_code == 401, path
    assert app_module.OPERATOR_ONLY == ("presence.", "sensor.zones", "sensor.lines", "sensor.adapter", "sensor.option",
                                        "sensor.view", "node.command", "node.status", "node.software",
                                        "rf.sweep")


def test_clothing_history(tmp_path):
    from signalweave_events.privacy import violation

    db = str(tmp_path / "events.db")
    core = CoreService(db)
    person = ev(DAY, "vision.person.entered", track_id="t1", upper_color="blue", lower_color="gray")
    store(core, person, ev(DAY, "vision.person.entered", track_id="t2", upper_color="red"),
          ev(DAY, "vision.person.entered", track_id="t3"))
    for value in ("navy", ["blue"], {"mac": "hidden"}):
        bad = {**person, "metadata": {"track_id": "t4", "upper_color": value}}
        assert violation(bad)
        assert core.ingest(json.dumps(bad), DAY) == "rejected"
    core.close()
    c = client(db, tmp_path, "operator")
    q = "/api/history?day=2026-03-03&upper_color=blue"
    result = c.get(q + "&lower_color=gray").json()
    assert result["total"] == 1 and result["events"][0]["event_id"] == person["event_id"]
    assert c.get(q + "&lower_color=red").json()["total"] == 0
    assert c.get(q + "&lower_color=navy").status_code == 422


def test_clothing_export_identifies_filters(tmp_path):
    db = str(tmp_path / "events.db")
    core = CoreService(db)
    store(core, ev(DAY, "vision.person.entered", track_id="t1", upper_color="blue"),
          ev(DAY, "vision.person.entered", track_id="t2", upper_color="red"))
    core.close()
    c = client(db, tmp_path, "admin")
    rows = c.get("/api/export?day=2026-03-03&upper_color=blue&coverage=rows").text.splitlines()
    assert json.loads(rows[0])["metadata"]["filters"]["upper_color"] == "blue"
    persons = [json.loads(row) for row in rows if json.loads(row)["event_type"] == "vision.person.entered"]
    assert [e["metadata"]["upper_color"] for e in persons] == ["blue"]


def test_synthetic_fusion_reviews(tmp_path):
    from signalweave_sim.multi_int import RAW_IDENTIFIER_VALUES, review_start, seed_review

    db = str(tmp_path / "fusion.db")
    core = CoreService(db, profile="lab")
    at = review_start(datetime.now(UTC))
    seed_review(core, at)
    store(core, ev(at, synthetic=False, node="real-only"))
    core.close()
    paths = ["/api/fusion/" + suffix for suffix in ("macro", "macro/export", "tactical")]
    for role in ("viewer", "operator"):
        with client(db, tmp_path, role) as c:
            for path in paths:
                assert c.get(path, params={"day": "2026-12-30"}).status_code == 403
    with client(db, tmp_path, "admin") as c:
        for path in paths:
            result = c.get(path, params={"day": at.date(), "group": "node"})
            assert result.status_code == 200, result.text[:200]
            assert "real-only" not in result.text
            assert not any(v in result.text for v in RAW_IDENTIFIER_VALUES)
        assert result.json()["associations"]["estimates"] == []
        assert c.get(paths[0] + "?since=2026-01-01T00:00:00Z&until=2026-12-31T00:00:00Z").status_code == 422
        data = c.get(paths[1] + f"?day={at.date()}&fmt=json&node=mobile-01").json()
        assert data["current"]["gaps"] == 1 and data["previous"]["patterns"] == 1
        assert "patterns" not in data and "associations" not in data


def test_lab_review_excludes_expired_and_raw_values(tmp_path):
    from signalweave_sim.multi_int import RAW_IDENTIFIER_VALUES, review_start, seed_review

    db = str(tmp_path / "events.db")
    at = review_start(datetime.now(UTC))
    core = CoreService(db, profile="lab")
    seed_review(core, at)
    sample = next(e for e in core.events() if e["event_type"] == "wireless.identifier_observed")
    old = at - timedelta(days=2)
    store(core, dict(sample, event_id="expired-selector", timestamp=format_ts(old)))
    core.close()
    auth = str(tmp_path / "auth.db")
    AuthStore(auth).set_user("admin", PW, "admin")
    app = create_app(db, auth, profile="lab", secure_cookie=False)
    with TestClient(app, base_url="http://localhost") as c:
        assert c.post("/api/login", json={"username": "admin", "password": PW}, headers=H).status_code == 200
        for path in ("tactical", "macro"):
            result = c.get("/api/fusion/" + path, params={"day": at.date()})
            assert len(result.json()["associations"]["estimates"]) == 2
            assert not any(v in result.text for v in RAW_IDENTIFIER_VALUES)
        data = c.get("/api/fusion/tactical", params={"day": old.date()}).json()
        assert data["macro"]["selector_observations"] == 0
