"""API tokens (ADR-0033): what one may read, that it can do nothing else, when it ends, and what is kept of it."""
import contextlib
import csv
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi import Depends
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from signalweave_api import tokens as tokens_module
from signalweave_api import users
from signalweave_api.app import create_app
from signalweave_api.auth import EVERYWHERE, AuthStore
from signalweave_api.tokens import ADDRESSES, KEPT_S, MAX_LIVE, PER_MINUTE, Refused, Tokens
from signalweave_core import CoreService, cameras
from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import EVENT_TYPES
from test_viewer_zones import PW, SYSTEM, AlertRules, H, Site, stop_clock

ROOT = Path(__file__).resolve().parents[1]
FIGURES = {"/api/summary", "/api/digest", "/api/progress", "/api/report", "/api/range", "/api/sensors",
           "/api/sensors/timeline", "/api/attention"}
OPERATORS = {"/api/nodes", "/api/storage", "/api/rf/baseline"}
EVENTS = {"/api/events", "/api/history", "/api/history/choices", "/api/alerts/history", "/api/rf"}
TOKEN_READS = FIGURES | OPERATORS | EVENTS
# of those, what a token that is limited to places reads too: the routes a limited account has (ADR-0041)
PLACE_READS = {"/api/summary", "/api/digest", "/api/progress", "/api/report", "/api/range", "/api/events",
               "/api/history", "/api/history/choices", "/api/alerts/history"}
DRIVE = [{"node_id": "pi", "sensor_id": "a-cam", "places": ["Drive"]}]
PUBLIC = {("GET", "/"): 200, ("GET", "/api/health"): 200, ("GET", "/metrics"): 404}  # as for anybody
CORE_TABLES = ("events", "settings", "node_commands", "node_command_meta", "presence_withdrawals", "attention_ignored",
               "attention_maintenance", "attention_forgotten", "rollup_weather")
NOT_VALID = (401, {"detail": "token not valid"})
NOT_NOW = "This is not available now. Try again later, or ask the person who looks after the server."


@pytest.fixture
def site(tmp_path):
    """a-cam saw a car in Den, which it masks now; someone is at home."""
    s = Site(tmp_path)
    s.report(300, "Den", "Drive")
    s.hidden = s.visit(290, "Den", "t1")
    s.visit(260, "Drive", "t2")
    s.report(200, "Drive")
    for minutes in (199, 60, 1):
        s.ok(minutes)
        s.report(minutes, "Drive")
    s.status(2)
    s.store("presence.enrolled_device", 100, sensor="ble", enrollment_ref="tablet", present=True)
    s.store("gps.fix", 90, sensor="gps", fix="3d", lat=12.3456, lon=65.4321)
    s.store("rf.band_power", 80, sensor="sdr", band="ism_433", power_dbm=-80.0, noise_floor_dbm=-90.0, occupancy=0.1)
    AlertRules(s.core).save(SYSTEM, s.now, s.now, "op")
    s.tokens = Tokens(AuthStore(s.auth))
    yield s
    s.core.close()


@pytest.fixture
def clock(monkeypatch):
    """The clock of the tokens, which stands still."""
    c = SimpleNamespace(now=time.time(), ticks=1000.0)
    monkeypatch.setattr(tokens_module, "time", SimpleNamespace(time=lambda: c.now, monotonic=lambda: c.ticks))
    return c


def recorded():
    """Refusals are recorded beside the answer: wait for those that are under way."""
    for thread in threading.enumerate():
        if thread.name == "token-record":
            thread.join(20)


def make(admin, name="tool", *, expect=200, **body):
    r = admin.post("/api/tokens", json={"name": name, "password": PW, **body}, headers=H)
    assert r.status_code == expect, r.text
    return SimpleNamespace(**r.json()) if expect == 200 else r.json()["detail"]


def bearer(token):
    return {"authorization": f"Bearer {token}"}


def new(site, address="testclient", **kw):
    return TestClient(site.app, base_url="http://localhost", client=(address, 50000), raise_server_exceptions=False,
                      **kw)


def reader(site, token, address="testclient"):
    return new(site, address, headers=bearer(token))


def url(site, path):
    span = f"since={format_ts(site.ago(days=2))}&until={format_ts(site.ago(hours=-1))}"
    return {"/api/report": f"/api/report?since={site.ago(days=2):%Y-%m-%d}&until={site.ago(days=-1):%Y-%m-%d}",
            "/api/range": "/api/range?since=2026-12-01", "/api/history": f"/api/history?{span}&limit=1000",
            "/api/events": "/api/events?limit=1000",
            "/api/history/choices": f"/api/history/choices?{span}"}.get(path, path)


def audited(site, *kinds):
    recorded()
    return [(k, d) for _, k, d in site.core.audit_log(2000) if k in kinds]


# -- which routes --------------------------------------------------------------------------------------------------
def walked(site, client, only=None):
    """(method, path) -> the answer, for every method of every route the app has now."""
    out = {}
    for route in site.app.routes:
        if isinstance(route, APIRoute) and (only is None or route.path in only):
            for method in sorted(route.methods):
                target = re.sub(r"\{[^}]+\}", "0123456789ab", url(site, route.path))
                out[method, route.path] = client.request(method, target, json=None if method == "GET" else {},
                                                         headers=H)
    return out


def dependencies(dependant):
    for d in dependant.dependencies:
        yield d.call
        yield from dependencies(d)


def takes_tokens(route):
    return any(".reads." in getattr(call, "__qualname__", "") for call in dependencies(route.dependant))


def calls_of(site, path):
    return next(list(dependencies(r.dependant)) for r in site.app.routes if getattr(r, "path", "") == path)


@pytest.mark.parametrize("cookie", [False, True])
@pytest.mark.parametrize("limited", [False, True])
def test_every_route_but_the_short_list_refuses_the_strongest_token(site, cookie, limited):
    """Also one that is added later by somebody who does not think of tokens."""
    admin = site.client("admin")
    token = make(admin, events=True, **({"places": DRIVE} if limited else {"view": "operator"})).token
    signed_in = calls_of(site, "/api/me")[0]
    site.app.get("/api/later")(lambda who=Depends(signed_in): "secret")
    client = admin if cookie else new(site)
    client.headers.update(bearer(token))
    got = walked(site, client)
    assert ("GET", "/api/later") in got and ("DELETE", "/api/countchecks/{check_id}") in got and len(got) > 70
    for (method, path), r in got.items():
        want = 200 if method == "GET" and path in TOKEN_READS else PUBLIC.get((method, path), 401)
        if limited and want == 200 and path in TOKEN_READS - PLACE_READS:
            want = 403
            assert "only the places it was given" in r.json()["detail"] or path in OPERATORS, (path, r.text)
        assert r.status_code == want, (method, path, r.status_code, r.text[:200])
        assert "set-cookie" not in r.headers, (method, path)
    if cookie:  # the session itself was not touched
        del client.headers["authorization"]
        assert client.get("/api/audit").status_code == 200


def test_the_short_list_is_the_routes_that_take_tokens_and_all_of_them_only_read(site):
    found = [r for r in site.app.routes if isinstance(r, APIRoute) and takes_tokens(r) and r.path != "/api/export"]
    assert {r.path for r in found} == TOKEN_READS and all(r.methods == {"GET"} for r in found)


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_a_token_changes_nothing_where_its_check_is_put_on_such_a_route_by_mistake(site, method):
    admin, ran = site.client("admin"), []
    token = make(admin, view="operator", events=True).token
    check = next(c for c in calls_of(site, "/api/sensors") if ".reads." in c.__qualname__)
    site.app.add_api_route("/api/mistake", lambda who=Depends(check): ran.append(who), methods=[method])
    r = reader(site, token).request(method, "/api/mistake", headers=H)
    assert r.status_code == 401 and ran == []
    assert admin.request(method, "/api/mistake", headers=H).status_code == 200 and len(ran) == 1


def test_a_token_does_not_help_to_sign_in(site):
    token = make(site.client("admin")).token
    for password in (PW, token, "x"):
        r = reader(site, token).post("/api/login", json={"username": "admin", "password": password}, headers=H)
        assert r.status_code == 401 and "set-cookie" not in r.headers


def test_reading_with_a_token_leaves_the_stored_data_as_it_is(site):
    token = make(site.client("admin"), view="operator", events=True).token

    def stored():
        return {t: sorted(repr(tuple(row)) for row in site.core.db.execute(f"SELECT * FROM {t}").fetchall())
                for t in CORE_TABLES}
    before = stored()
    assert before["events"]
    client = reader(site, token)
    for path in sorted(TOKEN_READS):
        assert client.get(url(site, path)).status_code == 200, path
    after = stored()
    for state in (before, after):  # but what the look at the needs-attention list keeps, as for a viewer
        state["settings"] = [row for row in state["settings"] if not row.startswith("('attention_")]
    assert after == before and any("alert_rules" in row for row in after["settings"])


def test_the_export_stays_shut_also_with_a_token_that_reads_no_events(site):
    r = reader(site, make(site.client("admin")).token).get("/api/export")
    assert r.status_code == 401


# -- what it sees --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("view", ["viewer", "operator"])
def test_a_token_gets_byte_for_byte_what_its_view_gets(site, monkeypatch, view):
    token = make(site.client("admin"), view=view, events=True).token
    stop_clock(monkeypatch, site.now + timedelta(seconds=1))
    person, tool = site.client(view), reader(site, token)
    said = ""
    for path in sorted(TOKEN_READS):
        a, b = person.get(url(site, path)), tool.get(url(site, path))
        assert a.status_code == b.status_code == (403 if view == "viewer" and path in OPERATORS else 200), path
        if a.status_code == 403:
            continue
        moves = {"/api/history": "next", "/api/storage": "free_disk_bytes"}.get(path)  # sealed anew, and others' files
        if moves:
            assert list({**a.json(), moves: 0}.items()) == list({**b.json(), moves: 0}.items())
        else:
            assert a.content == b.content, path
        said += b.text
        shows = [s for s in ("Den", "tablet", "12.3456", site.hidden[0]) if s in b.text]
        assert view == "operator" or not shows, (path, shows)
    if view == "operator":  # or the lines above show nothing
        assert all(s in said for s in ("Den", "tablet", "12.3456", site.hidden[0]))
        assert "Den" in tool.get(url(site, "/api/report")).text and "Den" in tool.get("/api/summary").text


def test_without_the_choice_a_token_reads_no_single_event(site):
    admin = site.client("admin")
    for view in ("viewer", "operator"):
        tool = reader(site, make(admin, view, view=view).token)
        assert {p: tool.get(url(site, p)).status_code for p in EVENTS} == dict.fromkeys(EVENTS, 403)
        assert {tool.get(url(site, p)).status_code for p in FIGURES} == {200}


OBSERVED = {
    "gps.fix": {"fix": "3d", "lat": 71.1234, "lon": 25.4321}, "contact.state": {"name": "gate", "open": True},
    "rf.band_power": {"band": "ism_868", "power_dbm": -71.5, "noise_floor_dbm": -90.0, "occupancy": 0.2},
    "rf.spectrum": {"band": "ism_868", "bins_dbm": [-71.5, -80.0]},
    "rf.sweep": {"band": "ism_868", "power_dbm": -40.5}, "weather.observation": {"temp_c": 3.5},
    "presence.enrolled_device": {"enrollment_ref": "phone", "present": False},
    "presence.unrecognized": {"present": True, "count": 1},
    "vision.motion.detected": {"area_fraction": 0.3},
    "sensor.view": {"view": "dark"},  # its end tells when a light was switched on
    **{kind: {"track_id": "marked"} if "track_id" in EVENT_TYPES[kind] else {} for kind in EVENT_TYPES
       if kind.startswith("vision.") and kind != "vision.motion.detected"}}


def unlike_a_label(site, minutes):
    """So many minutes ago, or a little more: a time on a full minute could be read as the label of an hour."""
    while format_ts(site.ago(minutes=minutes))[17:19] == "00":
        minutes += 0.05
    return minutes


@pytest.fixture
def busy(site):
    """As `site`, and of each kind of event that says what happened there is one more, at a time nothing else has. They
    come from sensors of their own that report their health as well. Rules ask for two of the kinds."""
    # The production store rejects wireless identifiers before any reader can see them.
    observations = {k for k in EVENT_TYPES if not k.startswith(("sensor.", "node.", "audit.")) or k == "sensor.view"}
    assert set(OBSERVED) | {"wireless.identifier_observed"} == observations
    site.marks = []
    for n, (kind, said) in enumerate(OBSERVED.items()):
        sensor = "a-cam" if kind.startswith(("vision.", "sensor.view")) else f"s-{kind.split('.')[0]}"
        at = unlike_a_label(site, 7.123 + 7.7317 * n)
        site.store(kind, at, sensor=sensor, zone="Drive" if kind.startswith("vision.") else None, **said)
        site.marks.append(format_ts(site.ago(minutes=at))[:19])
        site.ok(at + 3, sensor=sensor)
    # the camera is listed and was watched all along, or nothing would be noted of its view; and the light went on again
    for minutes in range(195, 0, -5):
        site.ok(minutes + 0.4)
    lit = unlike_a_label(site, 7.123 + 7.7317 * list(OBSERVED).index("sensor.view") - 4.321)
    site.store("sensor.view", lit, view="ok")
    site.marks.append(format_ts(site.ago(minutes=lit))[:19])
    cameras.update(site.core, site.now)
    for kind in ("presence.enrolled_device", "vision.vehicle.entered"):
        AlertRules(site.core).save({"kind": "activity", "type": kind, "zone": None, "days": list(range(7)), "start": 0,
                                    "end": 0, "source": "all", "cooldown": 30, "enabled": True}, site.now, site.now,
                                   "op")
    return site


def chosen(view):
    """What a token is made with: "places" is a viewer's token that is limited to the zone of the camera."""
    return {"places": DRIVE} if view == "places" else {"view": view}


@pytest.mark.parametrize("view", ["viewer", "operator", "places"])
def test_no_answer_to_a_token_without_events_has_one_or_its_time(busy, view):
    """Whatever route it is: also one that is added to the list later."""
    admin, found, answered = busy.client("admin"), {}, set()
    for events in (False, True):
        tool = reader(busy, make(admin, f"{events}", events=events, **chosen(view)).token)
        for path in sorted(TOKEN_READS):
            r = tool.get(url(busy, path))
            if r.status_code == 200:
                answered.add((path, events))
                hits = [m for m in busy.marks if m in r.text or m[11:] in r.text]
                hits += [w for w in ("phone", "marked", "gate", "71.1234", "-71.5", "presence.") if w in r.text]
                if hits:
                    found[path, events] = hits
    assert {path for path, events in found if not events} == set(), found
    figures = FIGURES & PLACE_READS if view == "places" else FIGURES | (OPERATORS if view == "operator" else set())
    assert {path for path, events in answered if not events} == figures
    # or the lines above show nothing
    telling = {"/api/events", "/api/history", "/api/alerts/history"}
    assert {path for path, _ in found} >= telling | (set() if view == "places" else {"/api/rf", "/api/sensors"})


@pytest.mark.parametrize("view", ["viewer", "operator", "places"])
@pytest.mark.parametrize("kind", ["presence.enrolled_device", "contact.state", "gps.fix", "rf.band_power",
                                  "rf.spectrum", "rf.sweep"])
def test_a_token_without_events_cannot_tell_that_one_came(busy, monkeypatch, kind, view):
    """However often it asks: nothing it reads changes, so nor does it learn when somebody comes home."""
    token = make(busy.client("admin"), **chosen(view)).token
    stop_clock(monkeypatch, busy.now + timedelta(seconds=1))

    def answers():
        busy.app = create_app(busy.db, busy.auth, secure_cookie=False)  # some answers are kept for a minute
        tool, out = reader(busy, token), {}
        for path in sorted(FIGURES | OPERATORS):
            r = tool.get(url(busy, path))
            out[path] = r.text
            if path == "/api/storage" and r.status_code == 200:  # bytes, which grow with everything
                out[path] = {k: v for k, v in r.json().items() if not k.endswith("_bytes")}
        return out
    before = answers()
    busy.store(kind, 0.25, sensor=f"s-{kind.split('.')[0]}", **OBSERVED[kind])
    assert answers() == before


def test_a_token_with_events_and_a_person_see_a_sensor_as_before(busy):
    admin = busy.client("admin")
    full = reader(busy, make(admin, view="operator", events=True).token).get("/api/sensors").json()
    assert full == admin.get("/api/sensors").json()
    less = reader(busy, make(admin, "less", view="operator").token).get("/api/sensors").json()
    assert set(less) == set(full) - {"ble", "gps", "sdr"}  # those never reported their own state
    last = [{name: s["last_seen"][:19] in busy.marks for name, s in found.items() if name != "a-cam"}
            for found in (full, less)]
    assert last[1] == dict.fromkeys(last[1], False) and all(last[0][name] for name in last[1])


def test_the_report_has_totals_by_day_and_week_and_never_a_time_of_a_visit(busy, monkeypatch):
    stop_clock(monkeypatch, busy.now + timedelta(seconds=1))
    admin = busy.client("admin")
    for view in ("viewer", "operator"):
        tool, person = reader(busy, make(admin, view, view=view).token), busy.client(view)
        for by in ("day", "week"):
            path = url(busy, "/api/report") + f"&by={by}"
            r = tool.get(path)
            assert r.status_code == 200 and r.content == person.get(path).content
            rows = list(csv.DictReader(io.StringIO(r.text)))
            assert any(row["vehicles"] not in ("", "0") for row in rows), rows[:2]
            assert not [m for m in busy.marks if m[11:] in r.text]


def test_a_count_check_is_closed_to_the_strongest_token(site):
    """It has the times at which somebody passed, and what is tapped on a phone writes."""
    tool = reader(site, make(site.client("admin"), view="operator", events=True).token)
    got = {key: r for key, r in walked(site, tool).items() if key[1].startswith("/api/countchecks")}
    assert len(got) >= 5 and {r.status_code for r in got.values()} == {401}


def test_a_token_without_events_gets_the_figures_in_the_time_zone_of_the_site(site):
    """Hours and days that begin elsewhere would narrow down when something came."""
    admin = site.client("admin")
    less, full = (reader(site, make(admin, f"{e}", view="operator", events=e).token) for e in (False, True))
    for path in ("/api/summary", "/api/digest", "/api/progress", url(site, "/api/report")):
        def ask(tool, name, path=path):
            return tool.get(f"{path}{'&' if '?' in path else '?'}tz={name}").status_code
        assert [ask(less, z) for z in ("UTC", "Asia/Kathmandu", "Etc/UTC", "x")] == [200, 403, 403, 422], path
        assert ask(full, "Asia/Kathmandu") == ask(admin, "Asia/Kathmandu") == 200


@pytest.mark.parametrize("view", ["viewer", "operator"])
def test_a_token_without_events_does_not_see_to_the_second_when_a_past_visit_leaves_the_figures(tmp_path, monkeypatch,
                                                                                               view):
    """The days before now would begin at any second: with a tool that asks each second, that one of the visit."""
    site = Site(tmp_path)
    site.app = create_app(site.db, site.auth, secure_cookie=False, tz_name="Asia/Kolkata")
    came = (site.now - timedelta(days=9)).replace(minute=52, second=10, microsecond=0)  # 22 past the hour there
    minutes = (site.now - came).total_seconds() / 60
    site.report(minutes + 1, "Drive")
    site.visit(minutes, "Drive", "t1")
    site.store("vision.vehicle.entered", minutes, zone="Drive", track_id="t2")  # and is still there
    site.report(1, "Drive")
    admin = site.client("admin")
    made = {events: make(admin, f"{events}", view=view, events=events).token for events in (False, True)}
    asked = [f"{path}?days={days}" for path in ("/api/summary", "/api/progress") for days in (9, 10)]

    def answers(events, after, at):
        stop_clock(monkeypatch, at + timedelta(seconds=after))
        tool = reader(site, made[events])
        got = [tool.get(path).json() for path in (*asked, "/api/digest")]
        return [[a.get(k) for k in ("provenance", "vehicles_present", "arrivals_by_day", "visits")] for a in got]
    for at in (came + timedelta(days=9), came + timedelta(days=7)):
        assert answers(False, -1, at) == answers(False, 1, at) == answers(False, 7 * 60, at)
        assert answers(True, -1, at) != answers(True, 1, at)  # or the line above shows nothing
    on_the_hour = came + timedelta(days=9)
    on_the_hour += timedelta(minutes=38)  # the next full hour there
    assert answers(False, -11, on_the_hour) != answers(False, 11, on_the_hour)
    site.core.close()


def test_the_weakest_token_is_what_one_gets_without_choosing(site):
    admin = site.client("admin")
    made = make(admin)
    (row,) = admin.get("/api/tokens").json()["tokens"]
    assert (row["view"], row["events"], row["state"], row["by"]) == ("viewer", False, "active", "admin")
    assert row["id"] == made.id and row["used"] is None
    assert abs(timedelta(days=90) - (parse_ts(row["ends"]) - parse_ts(row["made"]))) < timedelta(seconds=1)


# -- who makes one, and how ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("body", [
    {"name": ""}, {"name": " x"}, {"name": "x" * 41}, {"name": "a\n"}, {"name": "<b>"}, {"name": 5}, {"name": None},
    {"view": "admin"}, {"view": ["viewer"]}, {"view": None}, {"events": 1}, {"events": "true"}, {"events": None},
    {"days": 0}, {"days": 91}, {"days": 366}, {"days": 3650}, {"days": True}, {"days": 90.0}, {"days": None}])
def test_only_the_offered_choices_are_taken(site, body):
    admin = site.client("admin")
    make(admin, expect=422, **{"name": "tool", **body})
    assert admin.get("/api/tokens").json()["tokens"] == [] and audited(site, "token.created") == []


def test_the_longest_name_and_every_length_of_time(site):
    admin = site.client("admin")
    for days in (7, 30, 90, 365):
        make(admin, f"{days}".ljust(40, "x"), days=days)
    assert admin.get("/api/tokens").json()["days"] == [7, 30, 90, 365]


@pytest.mark.parametrize("password", [None, "", "wrong", 5, "x" * 257])
def test_an_open_session_alone_makes_no_token(site, password):
    admin = site.client("admin")
    assert "Not confirmed" in make(admin, expect=403, password=password)
    assert admin.get("/api/tokens").json()["tokens"] == []
    assert audited(site, "auth.confirm_failed") == ([("auth.confirm_failed", {"user": "admin", "from": "testclient"})]
                                                    if password == "wrong" else [])


def test_guessing_the_password_there_has_a_limit_like_the_sign_in(site):
    admin = site.client("admin")
    for _ in range(5):
        make(admin, expect=403, password="wrong")
    make(admin, expect=429)
    assert new(site).post("/api/login", json={"username": "admin", "password": PW}, headers=H).status_code == 200
    make(admin, expect=429)  # which a sign-in does not lift


def test_who_has_no_account_does_not_stop_a_person_who_is_signed_in(site):
    """Behind a container's port both can have one address."""
    admin, stranger = site.client("admin"), new(site)
    said = {stranger.post("/api/login", json={"username": f"n{n}", "password": "wrong"}, headers=H).status_code
            for n in range(21)}
    assert said == {401, 429}
    assert stranger.post("/api/login", json={"username": "admin", "password": "wrong"}, headers=H).status_code == 429
    make(admin)


def test_a_password_that_is_changed_meanwhile_makes_no_token(site):
    maker = site.tokens.maker("admin")
    AuthStore(site.auth).set_user("admin", PW, "admin")
    for who in (maker, None, site.tokens.maker("operator")):
        with pytest.raises(Refused, match="changed"):
            site.tokens.make("t", "viewer", False, 7, who, lambda _: pytest.fail("it was recorded"))


def test_names_are_used_once_at_a_time_and_there_are_at_most_twenty(site, clock):
    admin = site.client("admin")
    first = make(admin, "n0", days=7)
    assert "already" in make(admin, "n0", expect=409)
    for n in range(1, MAX_LIVE):
        make(admin, f"n{n}")
    assert str(MAX_LIVE) in make(admin, "more", expect=409)
    assert len(audited(site, "token.created")) == MAX_LIVE
    assert admin.post(f"/api/tokens/{first.id}/revoke", headers=H).status_code == 200
    make(admin, "n0")
    make(admin, "more", expect=409)
    clock.now += 91 * 86400  # those that are over do not count
    make(admin, "n0")


def test_two_at_once_do_not_get_one_name(site):
    maker = site.tokens.maker("admin")

    def one(_):
        try:
            return site.tokens.make("same", "viewer", False, 7, maker, lambda _: None)["id"]
        except Refused:
            return None
    with ThreadPoolExecutor(8) as pool:
        assert sum(map(bool, pool.map(one, range(8)))) == 1


def test_who_asks_for_the_same_name_while_one_is_made_does_not_get_it(site):
    maker, second = site.tokens.maker("admin"), []

    def record(_):
        second.append(pool.submit(site.tokens.make, "same", "viewer", False, 7, maker, lambda _: None))
        time.sleep(0.5)
    with ThreadPoolExecutor(1) as pool:
        site.tokens.make("same", "viewer", False, 7, maker, record)
        with pytest.raises(Refused, match="already"):
            second[0].result()


def test_there_is_no_token_without_its_record(site, monkeypatch, store_error):
    admin = site.client("admin")

    def fails(*a):
        raise store_error("full")
    with monkeypatch.context() as m:
        m.setattr(CoreService, "audit", fails)
        make(admin, expect=503)
    assert admin.get("/api/tokens").json()["tokens"] == []
    token = make(admin)
    with monkeypatch.context() as m:  # but one can always be stopped
        m.setattr(CoreService, "audit", fails)
        for _ in range(2):
            r = admin.post(f"/api/tokens/{token.id}/revoke", headers=H)
            assert (r.status_code, r.json()) == (200, {"revoked": True, "recorded": False})
    r = reader(site, token.token).get("/api/range")
    assert (r.status_code, r.json()) == NOT_VALID


def revoked_untold(site, monkeypatch):
    """An app whose audit log failed when a token was revoked."""
    admin = site.client("admin")
    token = make(admin)
    with monkeypatch.context() as m:
        m.setattr(CoreService, "audit", lambda *a: 1 / 0)
        admin.post(f"/api/tokens/{token.id}/revoke", headers=H)
    assert audited(site, "token.revoked") == []
    return [("token.revoked", {"by": "admin", "id": token.id, "name": "tool"})]


def test_a_revocation_that_could_not_be_recorded_is_recorded_with_the_next_one(site, monkeypatch):
    first, admin = revoked_untold(site, monkeypatch), site.client("admin")
    other = make(admin)
    for _ in range(2):
        assert admin.post(f"/api/tokens/{other.id}/revoke", headers=H).json() == {"revoked": True, "recorded": True}
    found = audited(site, "token.revoked")
    assert sorted(found, key=str) == sorted([*first, ("token.revoked", {**first[0][1], "id": other.id})], key=str)


def test_or_by_the_api_itself_however_late(site, clock, monkeypatch):
    monkeypatch.setattr(tokens_module, "TIDY_S", (0.05, 0.05))
    told = revoked_untold(site, monkeypatch)
    tokens = Tokens(AuthStore(site.auth))
    for _ in range(2):  # the store was away for longer than anything else is kept
        clock.now += KEPT_S + 1
        tokens.tidy()
    for _ in range(2):
        with TestClient(create_app(site.db, site.auth, secure_cookie=False), base_url="http://localhost"):
            time.sleep(0.5)
        assert audited(site, "token.revoked") == told
    assert stored(site, "tokens") == stored(site, "token_days") == []


def test_who_ends_a_token_gets_its_name_once(site):
    token = make(site.client("admin"), "grafana")
    assert [site.tokens.revoke(i) for i in (token.id, token.id, "0" * 8)] == ["grafana", "", None]


def test_it_is_recorded_too_if_the_account_that_made_the_token_is_deleted_first(site, monkeypatch):
    ((kind, told),) = revoked_untold(site, monkeypatch)
    AuthStore(site.auth).delete_user("admin")
    tokens, got = Tokens(AuthStore(site.auth)), []
    for _ in range(2):
        tokens.tell(got.append)
    assert got == [{"by": "admin", "id": told["id"]}]  # its name went with the account
    assert stored(site, "token_days") == []


def test_and_only_once_while_the_accounts_cannot_be_written(site, monkeypatch):
    ((kind, told),) = revoked_untold(site, monkeypatch)
    tokens, got, whole = Tokens(AuthStore(site.auth)), [], AuthStore(site.auth)._db

    def read_only():
        db = whole()
        db.execute("PRAGMA query_only=1")
        return db
    with monkeypatch.context() as m:
        m.setattr(tokens, "_db", read_only)
        for _ in range(3):
            with pytest.raises(sqlite3.OperationalError):
                tokens.tell(got.append)
    for _ in range(2):
        tokens.tell(got.append)
    assert got == [told] and stored(site, "token_days") == []


SIGNIN = ROOT / "apps/api/signalweave_api/static/signin.js"


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
@pytest.mark.parametrize("protocol", ["http:", "https:"])
def test_the_card_keeps_a_new_token_while_another_is_revoked(protocol):
    done = subprocess.run(["node", "-e", """
const assert = require("node:assert/strict");
const part = () => ({ textContent: "", hidden: true, focus() {}, reset() {}, querySelector: () => ({}),
  replaceChildren() { this.textContent = ""; }, elements: { limited: {}, view: {} } });
const parts = {}, $ = (s) => parts[s] ??= part();
let answer;
class SignedOut extends Error {}
let api = async () => { if (answer instanceof Error) throw answer; return answer; };
const table = () => {}, confirm = () => true, addEventListener = () => {}, tab = "Admin", shown = 1;
const location = { protocol: PROTOCOL, origin: `${PROTOCOL}//sw` };
""".replace("PROTOCOL", json.dumps(protocol)) + SIGNIN.read_text().replace('"use strict";', "") + """
(async () => {
  setUpTokens();
  answer = { id: "new", token: "swr_new" };
  const field = { value: "x" };
  loadTokens = async () => {};
  const target = { name: field, view: field, days: field, events: {}, limited: {}, password: field, code: field };
  globalThis.bySensor = (places) => places;
  const sent = [], real = api;
  api = async (path, o) => { sent.push(JSON.parse(o.body)); return real(); };
  const ticked = { ...target, limited: { checked: true }, reset() {} };
  await $("#tokenform").onsubmit({ preventDefault() {}, target: ticked });
  await $("#tokenform").onsubmit({ preventDefault() {}, target: { ...target, reset() {} } });
  assert.deepEqual(sent.map((b) => b.places), [[], undefined], "with the box ticked the key is sent, also while empty");
  api = real;
  assert.equal($("#tokentext").textContent, "swr_new");
  assert.equal($("#tokencurl").textContent.includes("--cacert ca.crt "), location.protocol === "https:");
  answer = { revoked: true, recorded: false };
  await revokeToken({ id: "old", name: "old" });
  assert.equal($("#tokentext").textContent, "swr_new");
  assert.equal($("#tokennew").hidden, false);
  assert.match($("#tokenmsg").textContent, /^old is revoked\. The audit log could not be written/);
  answer = Object.assign(new Error("later"), { status: 503 });
  await revokeToken({ id: "old", name: "old" });
  assert.match($("#tokenmsg").textContent, /^Not known whether old was revoked: later/);
  answer = Object.assign(new Error("no such token"), { status: 404 });
  await revokeToken({ id: "old", name: "old" });
  assert.match($("#tokenmsg").textContent, /^Could not revoke old/);
  answer = { revoked: true, recorded: true };
  await revokeToken({ id: "new", name: "new" });
  assert.equal($("#tokentext").textContent, "");
  assert.equal($("#tokennew").hidden, true);
  assert.equal($("#tokenmsg").textContent, "new is revoked.");
})().catch((e) => { console.error(e); process.exit(1); });
"""], capture_output=True, text=True, timeout=15)
    assert done.returncode == 0, done.stderr


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_the_card_sends_the_places_that_are_ticked(tmp_path):
    """The script of the picker with a stand-in for the page; the body is what `POST /api/tokens` takes (DRIVE)."""
    accounts = SIGNIN.with_name("accounts.js").read_text()

    def part(first, after):
        at = accounts.index(first)
        return accounts[at:accounts.index(after, at)]
    script = tmp_path / "picker.js"
    script.write_text("""
const assert = require("node:assert/strict");
const made = [];
const el = (tag) => { const n = { tag, children: [], textContent: "", hidden: false, setAttribute() {},
  append(...c) { this.children.push(...c); }, replaceChildren() { this.children = []; this.textContent = ""; },
  querySelector: () => ({}), focus() {}, reset() {}, elements: { limited: {}, view: {} } }; made.push(n); return n; };
const parts = {}, $ = (s) => parts[s] ??= el(s);
class SignedOut extends Error {}
const sent = [];
const api = async (path, o) => {
  const given = (place) => ({ node_id: "pi", sensor_id: "a-cam", place });
  if (path === "/api/accounts/places") return { places: ["Drive", "Gate"].map(given) };
  if (o) sent.push(JSON.parse(o.body));
  return { id: "new", token: "swr_new", tokens: [] };
};
const table = () => {}, addEventListener = () => {}, tab = "Admin", shown = 1;
const location = { protocol: "http:", origin: "http://sw" };
""" + accounts[:accounts.index("function placesChange(")] + part("function bySensor(", "\n}\n") + "\n}\n"
        + part("function cameraPlaces(", "function placesPicked(")
        + SIGNIN.read_text().replace('"use strict";', "") + """
(async () => {
  setUpTokens();
  const form = $("#tokenform"), f = form.elements, field = () => ({ value: "x" });
  Object.assign(f, { name: field(), view: field(), days: field(), events: {}, password: field(), code: field() });
  const tick = async () => { made.length = 0; f.limited.checked = true; await pickTokenPlaces();
    return made.filter((n) => n.tag === "input"); };
  const send = () => form.onsubmit({ preventDefault() {}, target: { ...f, reset() {} } });
  let boxes = await tick();
  assert.equal(boxes.length, 2);
  assert.deepEqual([f.view.value, f.view.disabled], ["viewer", true]);
  boxes[0].checked = true; boxes[0].onchange();
  boxes[1].checked = true; boxes[1].onchange();
  boxes[1].checked = false; boxes[1].onchange();
  await send();
  assert.deepEqual(sent.at(-1).places, DRIVE);
  assert.equal(sent.at(-1).view, "viewer");
  boxes = await tick();  // ticked again: nothing is left of what was ticked before
  await send();
  assert.deepEqual(sent.at(-1).places, []);
})().catch((e) => { console.error(e); process.exit(1); });
""".replace("DRIVE", json.dumps(DRIVE)))
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=15)
    assert done.returncode == 0, done.stderr


# -- limited to places ------------------------------------------------------------------------------------------
def test_a_limited_token_is_made_listed_and_recorded(site):
    admin = site.client("admin")
    made = make(admin, places=DRIVE, events=True)
    given = [{"node_id": "pi", "sensor_id": "a-cam", "place": "Drive"}]
    assert made.places == given
    assert admin.get("/api/tokens").json()["tokens"][0]["places"] == given
    assert audited(site, "token.created")[-1][1]["places"] == ["pi/a-cam/Drive"]
    events = reader(site, made.token).get("/api/events?limit=1000").json()
    assert events and {e["zone"] for e in events} == {"Drive"}
    whole_secret = make(admin, "whole").token
    listed = {t["name"]: t for t in admin.get("/api/tokens").json()["tokens"]}
    assert "places" not in listed["whole"]
    # sealed: a version without the table looks for the SHA-256 of the secret, and must not find the limited one
    with closing(sqlite3.connect(site.auth)) as db:
        hashes = dict(db.execute("SELECT name, hash FROM tokens").fetchall())
    for name, token, plain in (("tool", made.token, False), ("whole", whole_secret, True)):
        assert (hashes[name] == hashlib.sha256(token.split("_", 2)[2].encode()).hexdigest()) is plain, name


@pytest.mark.parametrize("body, expect", [
    ({"places": []}, 422), ({"places": None}, 422), ({"places": {}}, 422), ({"places": "Drive"}, 422),
    ({"places": [{"node_id": "pi", "sensor_id": "a-cam", "places": []}]}, 422),
    ({"places": DRIVE, "view": "operator"}, 422),
    ({"places": [{"node_id": "pi", "sensor_id": "a-cam", "places": ["Den"]}]}, 409),  # masked now
    ({"places": [{"node_id": "pi", "sensor_id": "a-cam", "places": ["Drive", "Attic"]}]}, 409)])
def test_what_cannot_be_given_makes_no_token_at_all(site, body, expect):
    admin = site.client("admin")
    make(admin, expect=expect, **body)
    assert admin.get("/api/tokens").json()["tokens"] == []
    assert audited(site, "token.created") == []


def test_tokens_refuses_places_for_an_operator_and_an_empty_list(site):
    """Also whoever calls it other than the route."""
    for view, places in (("operator", {("pi", "a-cam", "Drive")}), ("viewer", set())):
        with pytest.raises(Refused):
            site.tokens.make("t", view, False, 7, site.tokens.maker("admin"), lambda _: None, places=places)
    assert stored(site, "tokens") == [] == stored(site, "token_places")


@pytest.mark.parametrize("change", [
    "DELETE FROM token_places", "UPDATE tokens SET view='operator'",
    "INSERT INTO token_places SELECT id, 'pi', 'a-cam', 'Den' FROM tokens WHERE name='whole'"])
def test_a_file_that_was_changed_never_makes_a_token_see_more(site, change):
    admin = site.client("admin")
    limited, whole = make(admin, "limited", places=DRIVE).token, make(admin, "whole").token
    with closing(sqlite3.connect(site.auth)) as db, db:
        db.execute(change)
    r = reader(site, whole if change.startswith("INSERT") else limited).get("/api/summary")
    assert (r.status_code, r.json()) == NOT_VALID


@pytest.mark.parametrize("how", ["account", "age"])
def test_the_places_of_a_token_go_with_it(site, clock, how):
    admin = site.client("admin")
    make(admin, places=DRIVE, days=7)
    assert len(stored(site, "token_places")) == 1
    if how == "account":
        AuthStore(site.auth).delete_user("admin")
    else:
        clock.now += 7 * 86400 + KEPT_S + 1
        site.tokens.tidy()
        site.tokens.tidy()
    assert stored(site, "tokens") == [] == stored(site, "token_places")


def test_a_copy_has_no_places_of_tokens(site, tmp_path, snapshot_tool):
    make(site.client("admin"), places=DRIVE)
    snapshot_tool.snapshot(Path(site.auth), tmp_path / "copy.db", accounts=True)
    with closing(sqlite3.connect(tmp_path / "copy.db")) as db:
        assert db.execute("SELECT count(*) FROM token_places").fetchone() == (0,)


BEFORE_PLACES = "7c14a29"  # the last commit whose tokens could not be limited


def test_a_version_from_before_the_places_refuses_a_limited_token(site, tmp_path):
    """Else a rollback would turn it into one that reads all that a viewer reads."""
    if subprocess.run(["git", "cat-file", "-e", f"{BEFORE_PLACES}^{{commit}}"], cwd=ROOT,
                      capture_output=True).returncode:
        pytest.skip("needs the history of the repository")
    admin = site.client("admin")
    limited, whole = make(admin, "limited", places=DRIVE).token, make(admin, "whole").token
    tree = subprocess.run(["git", "archive", BEFORE_PLACES, "apps", "packages"], cwd=ROOT, check=True,
                          capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(tmp_path)], input=tree, check=True)
    path = os.pathsep.join(str(tmp_path / p) for p in ("apps/api", "apps/core", "packages/analytics",
                                                       "packages/event-schema", "packages/plugin-sdk"))
    done = subprocess.run([sys.executable, "-c", """
import sys
from signalweave_api import tokens
from signalweave_api.auth import AuthStore
print(tokens.__file__)
for secret in sys.argv[2:]:
    good, why = tokens.Tokens(AuthStore(sys.argv[1])).check("Bearer " + secret)
    print(why["reason"] if good is None else "reads")
""", site.auth, limited, whole], cwd=tmp_path, env={**os.environ, "PYTHONPATH": path}, capture_output=True,
                          text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    where, *said = done.stdout.split()
    assert where.startswith(str(tmp_path)) and said == ["unknown", "reads"]


# -- when it ends --------------------------------------------------------------------------------------------------
def test_it_ends_to_the_second_and_stays_listed_for_a_while(site, clock):
    admin = site.client("admin")
    token = make(admin, days=7)
    tool, start = reader(site, token.token), clock.now
    clock.now = start + 7 * 86400 - 0.001
    assert tool.get("/api/range").status_code == 200
    clock.now = start + 7 * 86400
    r = tool.get("/api/range")
    assert (r.status_code, r.json()) == NOT_VALID
    assert [d["reason"] for _, d in audited(site, "token.refused")] == ["ended"]

    def listed():
        return [t["state"] for t in admin.get("/api/tokens").json()["tokens"]]
    clock.now = start + 7 * 86400 + KEPT_S
    assert listed() == ["ended"]
    clock.now += 0.01
    assert listed() == []


def test_a_revoked_one_is_refused_from_the_next_request_on(site, clock):
    admin = site.client("admin")
    token = make(admin)
    tool = reader(site, token.token)
    assert tool.get("/api/range").status_code == 200
    for _ in range(2):  # twice is no error, and one record
        assert admin.post(f"/api/tokens/{token.id}/revoke", headers=H).json() == {"revoked": True, "recorded": True}
    r = tool.get("/api/range")
    assert (r.status_code, r.json()) == NOT_VALID
    assert audited(site, "token.revoked") == [("token.revoked", {"by": "admin", "id": token.id, "name": "tool"})]
    assert audited(site, "token.refused") == [("token.refused", {"id": token.id, "reason": "revoked",
                                                                 "from": "testclient"})]
    (row,) = admin.get("/api/tokens").json()["tokens"]
    assert row["state"] == "revoked" and row["revoked"]
    with closing(sqlite3.connect(site.auth)) as db:
        assert db.execute("SELECT hash FROM tokens").fetchall() == [("",)]
    assert admin.post("/api/tokens/00000000/revoke", headers=H).status_code == 404
    clock.now += KEPT_S + 1
    assert admin.get("/api/tokens").json()["tokens"] == []


@pytest.mark.parametrize("change", ["password", "demoted", "deleted", "deleted by an older version"])
def test_it_ends_with_its_makers_password_role_or_account(site, change):
    accounts = AuthStore(site.auth)
    accounts.set_user("ann", PW, "admin")
    ann = new(site)
    ann.post("/api/login", json={"username": "ann", "password": PW}, headers=H)
    tool, other = reader(site, make(ann).token), reader(site, make(site.client("admin"), "other").token)
    assert tool.get("/api/range").status_code == 200
    if change == "deleted":
        accounts.delete_user("ann")
        accounts.set_user("ann", PW, "admin")  # an account made anew does not wake it
    elif change == "deleted by an older version":
        with closing(sqlite3.connect(site.auth)) as db:
            db.execute("DELETE FROM users WHERE name='ann'")
            db.commit()
    else:
        accounts.set_user("ann", PW, "admin" if change == "password" else "operator")
    r = tool.get("/api/range")
    assert (r.status_code, r.json()) == NOT_VALID and other.get("/api/range").status_code == 200
    states = {t["name"]: t["state"] for t in site.client("admin").get("/api/tokens").json()["tokens"]}
    assert states == {"other": "active", **({} if change == "deleted" else {"tool": "maker_changed"})}
    assert [d["reason"] for _, d in audited(site, "token.refused")] == [
        "unknown" if change == "deleted" else "maker_changed"]


def test_nothing_of_a_deleted_account_is_left(site):
    accounts = AuthStore(site.auth)
    accounts.set_user("ann", PW, "admin")
    ann = new(site)
    ann.post("/api/login", json={"username": "ann", "password": PW}, headers=H)
    make(ann)
    make(site.client("admin"), "other")

    def names():
        with closing(sqlite3.connect(site.auth)) as db:
            return [{n for (n,) in db.execute(f"SELECT {c} FROM {t}")}
                    for t, c in (("users", "name"), ("sessions", "name"), ("tokens", "maker"))]
    before = names()
    assert all("ann" in found for found in before)
    accounts.delete_user("ann")
    assert names() == [found - {"ann"} for found in before]


def test_one_that_was_made_with_a_clock_far_ahead_is_refused(site, clock):
    """Or it would be good for longer than a year."""
    admin, start = site.client("admin"), clock.now
    clock.now = start + 3000 * 86400
    ahead = make(admin, "ahead", days=365)
    tool = reader(site, ahead.token)
    assert tool.get("/api/range").status_code == 200
    clock.now = start
    r = tool.get("/api/range")
    assert (r.status_code, r.json()) == NOT_VALID
    (row,) = admin.get("/api/tokens").json()["tokens"]
    assert row["state"] == "ahead"
    assert [d["reason"] for _, d in audited(site, "token.refused")] == ["ahead"]
    make(admin, "ahead")  # it does not count
    clock.now = start + 3000 * 86400 - tokens_module.AHEAD_S
    assert tool.get("/api/range").status_code == 200  # a small step back does not matter
    clock.now -= 0.01
    assert tool.get("/api/range").status_code == 401


def test_a_role_that_was_changed_in_the_file_alone_ends_it_too(site):
    tool = reader(site, make(site.client("admin")).token)
    with closing(sqlite3.connect(site.auth)) as db:
        db.execute("UPDATE users SET role='operator' WHERE name='admin'")
        db.commit()
    assert tool.get("/api/range").status_code == 401


# -- how it is given -----------------------------------------------------------------------------------------------
def test_only_the_header_is_looked_at(site):
    token = make(site.client("admin"), view="operator", events=True).token
    client = new(site)
    for r in (client.get(f"/api/sensors?token={token}&access_token={token}"),
              client.request("GET", "/api/sensors", json={"token": token}),
              client.get("/api/sensors", headers={"cookie": f"sw_session={token}"}),
              client.get("/api/sensors", headers={"x-api-key": token})):
        assert (r.status_code, r.json()) == (401, {"detail": "not signed in"})


def test_one_answer_for_every_token_that_is_not_good(site, clock):
    admin = site.client("admin")
    gone, ended, good = make(admin, "gone"), make(admin, "ended", days=7), make(admin, "good")
    admin.post(f"/api/tokens/{gone.id}/revoke", headers=H)
    clock.now += 8 * 86400
    head, _, secret = good.token.rpartition(f"{good.id}_")
    bad = [gone.token, ended.token, f"{head}00000000_{secret}", f"{head}{good.id}_{'A' * 43}", good.token[:-1],
           good.token + "x", good.token + " x", "swr_", f"x{good.token}", good.token.upper().replace("SWR_", "swr_"),
           f"{good.token}, Bearer {good.token}"]
    for path in ("/api/range", "/api/nodes", "/api/events"):
        answers = [reader(site, t).get(path) for t in bad]
        assert {(r.status_code, r.content) for r in answers} == {(401, answers[0].content)}
        assert {tuple(sorted(r.headers.items())) for r in answers} == {tuple(sorted(answers[0].headers.items()))}
    assert answers[0].json() == NOT_VALID[1]
    for scheme, status in (("Bearer", 200), ("bearer", 200), ("Basic", 401), ("", 401)):
        r = new(site).get("/api/range", headers={"authorization": f"{scheme} {good.token}"})
        assert r.status_code == status, scheme
    # whoever has only the public id learns nothing, and cannot put refusals on the account of that token
    ids = {d.get("id") for _, d in audited(site, "token.refused")}
    assert ids == {None, gone.id, ended.id}


def test_a_request_with_a_token_is_judged_by_the_token_alone(site):
    admin = site.client("admin")
    token = make(admin).token
    assert admin.get("/api/nodes").status_code == 200
    assert admin.get("/api/nodes", headers=bearer(token)).status_code == 403
    assert admin.get("/api/range", headers=bearer("swr_no")).status_code == 401
    two = [("authorization", "Basic eDp5"), ("authorization", f"Bearer {token}")]
    assert admin.get("/api/nodes", headers=two).status_code == 401
    assert admin.get("/api/nodes", headers={"authorization": "Basic eDp5"}).status_code == 200  # none of ours


def test_the_token_of_the_metrics_and_these_open_nothing_of_each_other(tmp_path):
    s = Site(tmp_path)
    s.app = create_app(s.db, s.auth, secure_cookie=False, metrics_token="m-token")
    token = make(s.client("admin"), view="operator", events=True).token
    assert reader(s, token).get("/metrics").status_code == 404
    assert reader(s, "m-token").get("/metrics").status_code == 200
    assert {reader(s, "m-token").get(url(s, p)).status_code for p in TOKEN_READS} == {401}
    s.core.close()


BY_COMMAND = {"by": "a command on the server"}


def test_use_of_the_metrics_token_is_recorded_once_a_day_for_each_address(site):
    site.app = create_app(site.db, site.auth, secure_cookie=False, metrics_token="m-token")
    for ip in ["192.0.2.1"] * 3 + [f"192.0.2.{n}" for n in range(2, 12)]:
        assert reader(site, "m-token", ip).get("/metrics").status_code == 200
        recorded()
    said = audited(site, "metrics.used")
    assert said == [("metrics.used", {"from": f"192.0.2.{n}"}) for n in range(1, tokens_module.ADDRESSES + 1)]
    assert reader(site, "wrong", "192.0.2.99").get("/metrics").status_code == 404
    recorded()
    assert audited(site, "metrics.used") == said


def test_a_revocation_on_the_server_that_could_not_be_recorded_is_recorded_later(site, tmp_path, monkeypatch, capsys):
    token = make(site.client("admin"), "my tool")
    monkeypatch.setattr(sys, "argv", ["users", "revoke-token", token.id, "--db", site.auth,
                                      "--core-db", str(tmp_path / "not-there.db")])
    users.main()
    assert "not in the audit log yet (FileNotFoundError)" in capsys.readouterr().out
    assert not audited(site, "token.revoked") and not (tmp_path / "not-there.db").exists()
    Tokens(AuthStore(site.auth)).tell(lambda detail: site.core.audit(site.now, "token.revoked", detail))
    assert audited(site, "token.revoked") == [("token.revoked", BY_COMMAND | {"id": token.id, "name": "my tool"})]


# -- the secret ----------------------------------------------------------------------------------------------------
def test_the_secret_is_shown_once_and_is_nowhere_else(site, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    admin = site.client("admin")
    r = admin.post("/api/tokens", json={"name": "tool", "password": PW}, headers=H)
    token = r.json()["token"]
    assert re.fullmatch(r"swr_[0-9a-f]{8}_[A-Za-z0-9_-]{43}", token) and set(r.json()) == {"id", "token"}
    secret = token.split("_", 2)[2]
    tool = reader(site, token)
    texts = [tool.get(url(site, p)).text for p in sorted(TOKEN_READS)]
    texts += [tool.get("/api/me").text, tool.post("/api/tokens", json={}, headers=H).text, tool.get("/metrics").text]
    texts += [admin.get(p).text for p in ("/api/tokens", "/api/audit?limit=2000")]
    texts.append(admin.post(f"/api/tokens/{r.json()['id']}/revoke", headers=H).text)
    texts += [tool.get("/api/range").text, caplog.text]
    texts += [repr([tuple(row) for row in site.core.db.execute(f"SELECT * FROM {t}").fetchall()])
              for t in (*CORE_TABLES, "audit")]
    assert len(texts) > 30 and not [t[:200] for t in texts if secret in t]
    for path in tmp_path.iterdir():
        with contextlib.suppress(FileNotFoundError):  # a journal of SQLite: the use of a token is written beside
            assert secret.encode() not in path.read_bytes(), path.name


def test_no_two_tokens_share_a_secret_or_an_id(site):
    admin = site.client("admin")
    made = [make(admin, f"n{n}").token for n in range(MAX_LIVE)]
    assert len({t.split("_", 2)[1] for t in made}) == len({t.split("_", 2)[2] for t in made}) == MAX_LIVE


def test_a_sign_in_deletes_the_sessions_that_are_over(site):
    site.client("admin")
    with closing(sqlite3.connect(site.auth)) as db:
        db.execute("UPDATE sessions SET expires=1")
        db.commit()
        site.client("viewer")
        assert db.execute("SELECT name FROM sessions").fetchall() == [("viewer",)]


# -- limits and records --------------------------------------------------------------------------------------------
def test_the_limits_are_those_that_the_documents_name():
    assert (MAX_LIVE, KEPT_S, PER_MINUTE, ADDRESSES) == (20, 30 * 24 * 3600, 60, 5)
    assert (tokens_module.DAYS_KEPT, tokens_module.AHEAD_S, tokens_module.TIDY_S) == (3, 300, (300, 3600))


def test_sixty_a_minute_for_each_token_and_then_when_to_ask_again(site, clock):
    admin = site.client("admin")
    one, two = (reader(site, make(admin, n).token) for n in ("one", "two"))
    clock.ticks = 5000.0
    assert one.get("/api/range").status_code == 200
    clock.ticks += 10.5
    assert {one.get("/api/range").status_code for _ in range(PER_MINUTE - 1)} == {200}
    r = one.get("/api/range")
    assert r.status_code == 429 and r.headers["retry-after"] == "50"
    assert two.get("/api/range").status_code == 200 and admin.get("/api/range").status_code == 200
    clock.ticks = 5059.9
    assert one.get("/api/range").headers["retry-after"] == "1"
    clock.ticks = 5060.0
    assert [one.get("/api/range").status_code for _ in range(2)] == [200, 429]


def test_a_tool_that_asks_all_the_time_leaves_few_records(site, clock):
    token = make(site.client("admin"), view="operator", events=True)
    clients = [reader(site, token.token, f"192.0.2.{n}") for n in range(10)]
    for n in range(1000):
        clock.ticks += 1.1
        assert clients[n % 10].get("/api/range").status_code == 200
    used = audited(site, "token.used")
    assert used == [("token.used", {"id": token.id, "name": "tool", "from": f"192.0.2.{n}"}) for n in range(ADDRESSES)]
    clock.ticks += 60
    for _ in range(3):
        for c in clients[:2]:
            assert c.get(url(site, "/api/report")).status_code == 200
    assert [d["by"] for _, d in audited(site, "data.report")] == ["token:tool"]
    site.client("viewer").get(url(site, "/api/report"))
    site.client("viewer").get(url(site, "/api/report"))
    assert [d["by"] for _, d in audited(site, "data.report")] == ["token:tool", "viewer", "viewer"]


def test_refusals_are_recorded_a_few_times_and_all_unknown_ones_count_as_one(site):
    admin = site.client("admin")
    gone = make(admin)
    admin.post(f"/api/tokens/{gone.id}/revoke", headers=H)
    for n in range(10):
        for token in (f"swr_{n:08x}_{'A' * 43}", "swr_x", gone.token):
            assert reader(site, token, f"192.0.2.{n}").get("/api/sensors").status_code == 401
            recorded()
    assert audited(site, "token.refused") == [
        ("token.refused", d) for n in range(ADDRESSES) for d in (
            {"reason": "unknown", "from": f"192.0.2.{n}"},
            {"id": gone.id, "reason": "revoked", "from": f"192.0.2.{n}"})]
    # nobody is locked out by them
    assert reader(site, make(admin, "good").token, "192.0.2.1").get("/api/sensors").status_code == 200


def stored(site, table):
    with closing(sqlite3.connect(site.auth)) as db:
        return db.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()


def test_the_next_day_is_recorded_again(site, clock):
    seen, start = [], clock.now
    for day in (0, 0, 1, 1):
        clock.now = start + day * 86400
        site.tokens.once_a_day("used:x", "a", lambda day=day: seen.append(day))
    assert seen == [0, 1] and len(stored(site, "token_days")) == 2


def test_a_clock_that_is_put_right_across_midnight_records_nothing_twice(site, clock):
    seen, midnight = [], (clock.now // 86400 + 1) * 86400
    for at in (1, -1, 1, 400 * 86400, 1, -1):  # the last but two: a year ahead for a moment
        clock.now = midnight + at
        site.tokens.once_a_day("used:x", "a", lambda at=at: seen.append(at))
        site.tokens.tidy()
    assert seen == [1, -1, 400 * 86400]


@pytest.mark.parametrize("second", [1, 86399])
def test_the_addresses_of_a_day_go_three_days_after_it(site, clock, second):
    midnight = clock.now // 86400 * 86400

    def left(*looks):
        """Of the days from 5 before to 15 after, those that are left after looks at these days."""
        with closing(sqlite3.connect(site.auth)) as db:
            db.execute("DELETE FROM token_days")
            db.executemany("INSERT INTO token_days VALUES (?,?,'a')",
                           [(f"{n}", tokens_module._day(midnight + n * 86400)) for n in range(-5, 16)])
            db.commit()
        tokens = Tokens(AuthStore(site.auth))
        for day in looks:
            clock.now = midnight + day * 86400 + second
            tokens.tidy()
        return sorted(int(what) for what, *_ in stored(site, "token_days"))
    assert left(0) == [*range(-5, 16)]
    assert left(0, 0) == [*range(-3, 4)]
    assert left(0, 10) == left(10, 0) == [*range(-3, 14)]  # which of the two is right is not known


def test_what_is_past_is_deleted_while_nobody_makes_a_token(site, clock, monkeypatch):
    """Also at a start and with no request at all, but not because of a clock that is wrong for a moment."""
    monkeypatch.setattr(tokens_module, "TIDY_S", (0.05, 0.05))
    admin = site.client("admin")
    make(admin, "old", days=7)
    gone = make(admin, "gone")
    make(admin, "new", days=90)
    assert reader(site, gone.token).get("/api/range").status_code == 200
    admin.post(f"/api/tokens/{gone.id}/revoke", headers=H)
    start = clock.now

    def left(at):
        clock.now = at
        with TestClient(create_app(site.db, site.auth, secure_cookie=False), base_url="http://localhost"):
            time.sleep(0.6)
        return sorted(name for _, _, name, *_ in stored(site, "tokens")), len(stored(site, "token_days"))
    assert left(start) == (["gone", "new", "old"], 1)
    assert left(start + KEPT_S - 1) == (["gone", "new", "old"], 0)
    assert left(start + KEPT_S + 1) == (["new", "old"], 0)
    assert left(start + 7 * 86400 + KEPT_S + 1) == (["new"], 0)
    tokens = Tokens(AuthStore(site.auth))
    clock.now = start
    tokens.tidy()
    clock.now = start + 4000 * 86400
    tokens.tidy()
    clock.now = start
    tokens.tidy()
    assert [name for _, _, name, *_ in stored(site, "tokens")] == ["new"]


def test_who_asks_while_the_record_is_written_waits_and_makes_none(site):
    with ThreadPoolExecutor(1) as pool:
        seen, second = [], []

        def record():
            second.append(pool.submit(site.tokens.once_a_day, "used:x", "a", lambda: seen.append(2)))
            time.sleep(0.5)  # it has looked by now, and seen no record
            seen.append(1)
        site.tokens.once_a_day("used:x", "a", record)
        assert second[0].result() is True and seen == [1]


def test_who_would_wait_long_for_the_record_of_another_is_told_so(site):
    begun, go, seen = threading.Event(), threading.Event(), []

    def record():
        begun.set()
        assert go.wait(20)
    for start in (site.tokens.try_once_a_day, site.tokens.once_a_day):  # beside an answer, or before it
        begun.clear(), go.clear(), seen.clear()
        with ThreadPoolExecutor(1) as pool:
            what = start.__name__
            first = pool.submit(start, what, "a", record)
            assert begun.wait(20)
            assert site.tokens.once_a_day(what, "a", lambda: pytest.fail("it was recorded")) is False
            assert site.tokens.once_a_day(f"{what} of another", "a", lambda: seen.append(1)) is True and seen == [1]
            go.set()
            first.result()
            recorded()
            assert site.tokens.once_a_day(what, "a", lambda: pytest.fail("twice")) is True


def test_a_process_that_ends_before_the_record_is_written_does_not_count_as_one(site):
    left = """
import os, sys
from signalweave_api.auth import AuthStore
from signalweave_api.tokens import Tokens
Tokens(AuthStore(sys.argv[1])).once_a_day("used:x", "a", lambda: os._exit(7))
"""
    path = os.pathsep.join(p for p in sys.path if p)
    assert subprocess.run([sys.executable, "-c", left, site.auth], env={**os.environ, "PYTHONPATH": path},
                          timeout=60).returncode == 7
    seen = []
    assert site.tokens.once_a_day("used:x", "a", lambda: seen.append(1)) and seen == [1]


def test_accounts_that_cannot_be_written_neither_lose_a_record_nor_repeat_it(site, clock, monkeypatch):
    """The disk may be full for one of the two databases, or for both."""
    whole, seen = site.tokens._db, []

    def unwritable():
        db = whole()
        db.execute("PRAGMA query_only=ON")
        return db

    def fails():
        raise RuntimeError
    monkeypatch.setattr(site.tokens, "_db", unwritable)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            site.tokens.once_a_day("used:x", "a", fails)
    for _ in range(2):
        for n in range(ADDRESSES + 2):
            assert site.tokens.once_a_day("used:x", f"{n}", lambda n=n: seen.append(n))
    assert seen == [*range(ADDRESSES)]
    clock.now += 86400
    assert site.tokens.once_a_day("used:x", "0", lambda: seen.append("next day")) and seen[-1] == "next day"
    monkeypatch.setattr(site.tokens, "_db", whole)
    clock.now += 86400
    assert site.tokens.once_a_day("used:x", "0", lambda: seen.append("the day after"))
    assert len(stored(site, "token_days")) == 1 and seen[-1] == "the day after"


def test_a_flood_of_unknown_tokens_hides_no_record_of_a_known_one(site, monkeypatch):
    """Also while the records of the unknown ones hang, or nothing is left to record of them."""
    admin = site.client("admin")
    good, gone = (make(admin, name) for name in ("good", "gone"))
    admin.post(f"/api/tokens/{gone.id}/revoke", headers=H)
    go, audit = threading.Event(), CoreService.audit

    def slow(self, at, kind, detail):
        if detail.get("reason") == "unknown":
            assert go.wait(20)
        audit(self, at, kind, detail)
    monkeypatch.setattr(CoreService, "audit", slow)
    assert reader(site, "swr_x").get("/api/range").status_code == 401  # its record hangs from now on
    assert reader(site, gone.token).get("/api/range").status_code == 401
    assert reader(site, good.token).get("/api/attention").status_code == 200
    for _ in range(200):
        if sum(kind in ("token.used", "token.refused") for _, kind, _ in site.core.audit_log(100)) == 2:
            break
        time.sleep(0.05)
    go.set()
    kinds = [(kind, d.get("reason")) for kind, d in audited(site, "token.used", "token.refused")]
    assert sorted(kinds[:2]) == [("token.refused", "revoked"), ("token.used", None)]
    assert kinds[2:] == [("token.refused", "unknown")]


def test_a_request_with_nothing_to_record_takes_no_place(site):
    site.tokens.once_a_day("refused:", "a", lambda: None)
    due, inside, go = site.tokens._due, threading.Event(), threading.Event()

    def slow(what, address):
        out = due(what, address)
        if address == "a":
            inside.set()
            assert go.wait(20)
        return out
    site.tokens._due = slow
    seen = []
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(site.tokens.try_once_a_day, "refused:", "a", lambda: pytest.fail("twice"))
        assert inside.wait(20)
        site.tokens.try_once_a_day("refused:", "b", lambda: seen.append(1))
        for _ in range(200):
            if seen:
                break
            time.sleep(0.02)
        go.set()
        first.result()
    assert seen == [1]


def test_who_is_recorded_already_does_not_wait_for_the_record_of_another_address(site):
    site.tokens.once_a_day("used:x", "a", lambda: None)
    inside, go = threading.Event(), threading.Event()

    def slow():
        inside.set()
        assert go.wait(20)
    with ThreadPoolExecutor(1) as pool:
        other = pool.submit(site.tokens.once_a_day, "used:x", "b", slow)
        try:
            assert inside.wait(20)
            assert site.tokens.once_a_day("used:x", "a", lambda: pytest.fail("twice")) is True
        finally:
            go.set()
        assert other.result() is True


def test_a_thread_that_cannot_be_started_blocks_nothing(site, monkeypatch):
    def start(self):
        raise RuntimeError("can't start new thread")
    seen = []
    with monkeypatch.context() as m:
        m.setattr(threading.Thread, "start", start)
        site.tokens.try_once_a_day("refused:", "a", lambda: seen.append(1))
    assert site.tokens.once_a_day("refused:", "a", lambda: seen.append(2)) is True and seen == [2]


def test_a_record_that_failed_is_tried_again_and_two_at_once_make_one(site):
    def fails():
        raise RuntimeError
    with pytest.raises(RuntimeError):
        site.tokens.once_a_day("used:x", "a", fails)
    seen = []
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: site.tokens.once_a_day("used:x", "a", lambda: seen.append(1)), range(8)))
    assert seen == [1]


def test_the_last_use_is_listed_and_written_once_a_minute(site, clock):
    admin = site.client("admin")
    token = make(admin).token

    def used():
        (row,) = admin.get("/api/tokens").json()["tokens"]
        return parse_ts(row["used"]).timestamp(), row["used_from"]
    start = clock.now
    assert reader(site, token, "192.0.2.1").get("/api/range").status_code == 200
    assert used() == (pytest.approx(start, abs=0.001), "192.0.2.1")
    clock.now, clock.ticks = start + 59, clock.ticks + 59.9
    reader(site, token, "192.0.2.2").get("/api/range")
    assert used()[1] == "192.0.2.1"
    clock.now, clock.ticks = start + 60, clock.ticks + 0.1
    reader(site, token, "192.0.2.2").get("/api/range")
    assert used() == (pytest.approx(start + 60, abs=0.001), "192.0.2.2")


# -- when the storage fails ----------------------------------------------------------------------------------------
def test_a_storage_fault_is_told_to_a_token_as_to_a_stranger(site, monkeypatch, store_error):
    admin = site.client("admin")
    tool = reader(site, make(admin, view="operator").token)
    assert tool.get("/api/storage").status_code == 200

    def fails(*a, **kw):
        raise store_error("full")
    monkeypatch.setattr(CoreService, "storage_stats", fails)
    assert "cannot use its storage" in admin.get("/api/storage").json()["detail"]
    r = tool.get("/api/storage")
    assert (r.status_code, r.json()) == (503, {"detail": NOT_NOW})


@pytest.mark.sqlite_only(reason="locks a SQLite file")
def test_wrong_tokens_stall_nobody_while_core_cannot_be_written(site):
    """Whoever sends them needs no account."""
    AuthStore(site.auth)
    with closing(sqlite3.connect(site.db)) as db, ThreadPoolExecutor(60) as pool:
        db.execute("BEGIN IMMEDIATE")
        begun = time.monotonic()
        answers = [pool.submit(reader(site, f"swr_{n:08x}_{'A' * 43}", f"192.0.2.{n}").get, "/api/range")
                   for n in range(60)]
        time.sleep(0.2)
        assert new(site).get("/api/health").status_code == 200
        assert site.tokens.maker("admin")
        assert AuthStore(site.auth).attempt("ip", "somebody")  # writes to the accounts
        assert {(a.result().status_code, a.result().json()["detail"]) for a in answers} == {(401, "token not valid")}
        assert time.monotonic() - begun < 5
        assert sum(t.name == "token-record" for t in threading.enumerate()) == 1
        db.rollback()
    assert len(audited(site, "token.refused")) == 1


def test_a_refusal_that_cannot_be_recorded_is_a_refusal_and_is_recorded_later(site, monkeypatch, store_error):
    def fails(*a):
        raise store_error("full")
    with monkeypatch.context() as m:
        m.setattr(CoreService, "audit", fails)
        for _ in range(2):
            r = reader(site, "swr_x").get("/api/storage")
            assert (r.status_code, r.json()) == NOT_VALID
            recorded()
    assert audited(site, "token.refused") == [] and stored(site, "token_days") == []
    assert reader(site, "swr_x").get("/api/storage").status_code == 401
    assert len(audited(site, "token.refused")) == 1


def test_while_a_first_use_is_being_recorded_other_routes_do_not_answer_without_a_record(site, monkeypatch):
    tool, go, audit = reader(site, make(site.client("admin")).token), threading.Event(), CoreService.audit

    def slow(self, *a):
        assert go.wait(20)
        audit(self, *a)
    monkeypatch.setattr(CoreService, "audit", slow)
    assert tool.get("/api/attention").status_code == 200
    r = tool.get("/api/range")
    go.set()
    assert (r.status_code, r.json()) == (503, {"detail": NOT_NOW})
    recorded()
    assert tool.get("/api/range").status_code == 200 and len(audited(site, "token.used")) == 1


def test_a_monitoring_tool_still_reads_what_needs_attention_when_nothing_can_be_recorded(site, monkeypatch,
                                                                                         store_error):
    tool = reader(site, make(site.client("admin"), view="operator").token)

    def fails(*a):
        raise store_error("full")
    with monkeypatch.context() as m:
        m.setattr(CoreService, "audit", fails)
        assert tool.get("/api/attention").status_code == 200
        recorded()
        others = sorted((FIGURES | OPERATORS) - {"/api/attention"})
        assert {tool.get(url(site, p)).status_code for p in others} == {503}
    assert audited(site, "token.used") == []
    assert tool.get("/api/attention").status_code == 200  # it is still tried
    assert len(audited(site, "token.used")) == 1


def test_accounts_that_cannot_be_written_do_not_stop_a_tool_that_was_seen_today(site, clock, monkeypatch):
    tool = reader(site, make(site.client("admin")).token)
    assert tool.get("/api/range").status_code == 200
    clock.ticks += 61

    def connect(*a, **kw):
        db = sqlite3.connect(site.auth, **kw)
        db.execute("PRAGMA query_only=ON")
        return db
    monkeypatch.setattr(tokens_module.AuthStore, "_db", connect)
    monkeypatch.setattr("signalweave_api.auth.sqlite3", SimpleNamespace(connect=connect))
    assert tool.get("/api/range").status_code == 200


# -- the command line, copies and other versions -------------------------------------------------------------------
def test_the_command_lists_and_revokes_without_the_secret(site, monkeypatch, capsys):
    token = make(site.client("admin"), "my tool", view="operator", events=True)

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["users", *args, "--db", site.auth])
        users.main()
        return capsys.readouterr().out
    assert re.fullmatch(rf"{token.id}  active +operator, single events  my tool  by admin, ends \d{{4}}-\d\d-\d\d\n",
                        run("tokens"))
    assert run("revoke-token", token.id, "--core-db", "none").startswith("The token is revoked.")
    assert "revoked" in run("tokens") and reader(site, token.token).get("/api/range").status_code == 401
    for args in (["revoke-token", "00000000"], ["revoke-token"], ["delete"], ["add"]):
        with pytest.raises(SystemExit) as end:
            run(*args)
        assert end.value.code


@pytest.mark.sqlite_only("the command looks for the file of the events database")
def test_a_revocation_on_the_server_is_in_the_audit_log_once(site, monkeypatch, capsys):
    token = make(site.client("admin"), "my tool")
    monkeypatch.setattr(sys, "argv", ["users", "revoke-token", token.id, "--db", site.auth, "--core-db", site.db])
    users.main()
    assert capsys.readouterr().out == "The token is revoked. The audit log has a record of it.\n"
    users.main()
    assert capsys.readouterr().out == "The token was revoked before.\n"  # it does not say what it cannot know
    assert audited(site, "token.revoked") == [
        ("token.revoked", {"by": "a command on the server", "id": token.id, "name": "my tool"})]


@pytest.fixture
def snapshot_tool(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import core_snapshot
    return core_snapshot


@pytest.mark.parametrize("tool", ["snapshot", "recover"])
def test_a_copy_has_no_tokens(site, tmp_path, snapshot_tool, tool):
    token = make(site.client("admin"), "secret-name").token
    assert reader(site, token, "192.0.2.77").get("/api/range").status_code == 200
    copy = tmp_path / "copy.db"
    getattr(snapshot_tool, tool)(Path(site.auth), copy, accounts=True)
    raw = copy.read_bytes()
    assert b"secret-name" not in raw and b"192.0.2.77" not in raw and b"secret-name" in Path(site.auth).read_bytes()
    site.auth = str(copy)
    restored = Tokens(AuthStore(site.auth))
    assert restored.listed() == [] and restored.check(f"Bearer {token}") == (None, {"reason": "unknown"})


def test_the_tables_of_the_released_version_keep_their_columns(site):
    """It writes `users` without naming them, and its snapshot tool refuses a file with others: a rollback would then
    put old accounts in the place of these."""
    with closing(sqlite3.connect(site.auth)) as db:
        found = {t: [r[1] for r in db.execute(f"PRAGMA table_info({t})")] for t in ("users", "sessions", "failures")}
    assert found == {"users": ["name", "role", "salt", "hash"], "sessions": ["token_hash", "name", "expires"],
                     "failures": ["key", "at"]}


RELEASED = "3ed3fdc"


@pytest.fixture
def released(tmp_path):
    """The source of the released version."""
    if subprocess.run(["git", "cat-file", "-e", f"{RELEASED}^{{commit}}"], cwd=ROOT, capture_output=True).returncode:
        pytest.skip("needs the history of the repository")
    out = tmp_path / "released"
    out.mkdir()
    tree = subprocess.run(["git", "archive", RELEASED, "apps", "packages", "scripts"], cwd=ROOT, check=True,
                          capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(out)], input=tree, check=True)
    path = os.pathsep.join(str(out / p) for p in ("apps/api", "apps/core", "packages/analytics",
                                                  "packages/event-schema", "packages/plugin-sdk"))

    def run(*args, **kw):
        done = subprocess.run([sys.executable, *map(str, args)], cwd=out, env={**os.environ, "PYTHONPATH": path},
                              capture_output=True, text=True, timeout=120, **kw)
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout
    where = run("-c", "import signalweave_api.auth as a; print(a.__file__, hasattr(a.AuthStore, 'confirm'))")
    assert where.startswith(str(out)) and where.endswith("False\n")
    run.scripts = out / "scripts"
    return run


SIGN_IN = """
import sys
from signalweave_api.auth import AuthStore
s = AuthStore(sys.argv[1])
assert s.attempt("ip", "admin")
token = s.login("admin", sys.argv[2], "ip")
assert s.session(token) == ("admin", "admin")
s.logout(token)
"""


def test_the_released_version_goes_on_with_these_accounts_and_the_other_way_round(site, tmp_path, released,
                                                                                    snapshot_tool):
    token = make(site.client("admin"))
    tool = reader(site, token.token)
    released("-c", SIGN_IN, site.auth, PW)
    released("-m", "signalweave_api.users", "add", "bob", "--role", "admin", "--db", site.auth, input=f"{PW}\n")
    assert tool.get("/api/range").status_code == 200, "going back and forward again does not end it"
    old_copy, new_copy, back = (tmp_path / n for n in ("old.db", "new.db", "back.db"))
    assert released(released.scripts / "core_snapshot.py", "backup", site.auth, old_copy, "--accounts"
                    ).startswith("4 accounts, 2 admin")  # its copy has the tokens
    assert snapshot_tool.snapshot(old_copy, back, accounts=True)[:2] == (4, 2)
    assert Tokens(AuthStore(str(back))).listed() == []  # they go when this version restores it
    snapshot_tool.snapshot(Path(site.auth), new_copy, accounts=True)
    assert released(released.scripts / "core_snapshot.py", "verify", new_copy, "--accounts").startswith("4 accounts")
    released("-c", SIGN_IN, new_copy, PW)
    released("-m", "signalweave_api.users", "add", "admin", "--role", "admin", "--db", site.auth, input=f"{PW}\n")
    assert tool.get("/api/range").status_code == 401, "its new password ends the tokens too"


def test_this_version_goes_on_with_accounts_of_the_released_one(tmp_path, released, snapshot_tool):
    auth = tmp_path / "their.db"
    released("-m", "signalweave_api.users", "add", "admin", "--role", "admin", "--db", auth, input=f"{PW}\n")
    with closing(sqlite3.connect(auth)) as db:
        assert "tokens" not in {n for (n,) in db.execute("SELECT name FROM sqlite_master")}
    assert snapshot_tool.snapshot(auth, tmp_path / "copy.db", accounts=True)[:2] == (1, 1)
    tokens = Tokens(AuthStore(str(auth)))
    made = tokens.make("t", "viewer", False, 7, tokens.maker("admin"), lambda _: None)
    assert tokens.check(f"Bearer {made['token']}")[0] == {"id": made["id"], "name": "t", "view": "viewer",
                                                          "events": False, "places": EVERYWHERE}


def test_what_is_recorded_of_a_new_token(site):
    token = make(site.client("admin"), "Home Assistant", view="operator", events=True, days=365)
    ((_, detail),) = audited(site, "token.created")
    assert detail == {"by": "admin", "id": token.id, "name": "Home Assistant", "view": "operator", "events": True,
                      "days": 365}
    assert json.dumps(detail).count(token.id) == 1


def test_a_token_that_there_is_no_room_for_is_refused_before_and_while_it_is_made(tmp_path):
    """Before, so that no code of a second step is used up for it; and then without a record."""
    store = AuthStore(str(tmp_path / "auth.db"))
    store.set_user("admin", PW, "admin")
    tokens, records = Tokens(store), []
    maker = tokens.maker("admin")
    tokens.room("one")
    tokens.make("one", "viewer", False, 30, maker, records.append)
    for attempt in (lambda: tokens.room("one"),
                    lambda: tokens.make("one", "viewer", False, 30, maker, records.append)):
        with pytest.raises(tokens_module.Refused):
            attempt()
    assert len(records) == 1
