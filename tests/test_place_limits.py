"""Accounts that see only the places they were given (ADR-0041): nothing else in any answer, no figure from which it
follows, and no way in with an older version. Which routes such an account has at all: tests/test_route_roles.py."""
import hashlib
import io
import json
import os
import random
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from signalweave_api import places, users
from signalweave_api.auth import AuthStore
from signalweave_api.places import Limits
from signalweave_api.secondstep import SecondStep
from signalweave_core import cameras
from signalweave_core.service import Places, _in_zones
from signalweave_events import format_ts
from test_api_tokens import RELEASED, released, snapshot_tool  # noqa: F401 - fixtures
from test_route_roles import LIMITED, URLS
from test_second_step import Site as Accounts
from test_second_step import clock, master, works  # noqa: F401 - fixtures
from test_server_upkeep import su
from test_viewer_zones import PW, UTC, H, Site, stop_clock

ROOT = Path(__file__).resolve().parents[1]
GATE, LINE, DOOR = ("pi", "a-cam", "Gate"), ("pi", "a-cam", "Kerb"), ("pi", "door", "Porch")
GONE = ("pi", "a-cam", "Pool")
DIAGONAL = [0.1, 0.1, 0.9, 0.9]


@pytest.fixture
def site(tmp_path):
    s = Site(tmp_path)
    yield s
    s.core.close()


@pytest.fixture
def accounts(tmp_path, master, clock):  # noqa: F811
    return Accounts(tmp_path, master, clock)


def limit(site, *places, name="viewer"):
    return Limits(AuthStore(site.auth)).change(name, places)


def query(site, **kw):
    kw = {"since": format_ts(site.ago(days=3)), "until": format_ts(site.ago(hours=-2)), "limit": 1000, **kw}
    return "&".join(f"{k}={v}" for k, v in kw.items())


# -- nothing of what was not given --------------------------------------------------------------------------------
FILTERS = ({}, {"order": "desc"}, {"zone": "Gate"}, {"zone": "Kerb"}, {"zone": "Porch"}, {"zone": "zz-Yard"},
           {"zone": "zz-Attic"}, {"sensor": "a-cam"}, {"sensor": "zz-cam"}, {"node": "pi"}, {"node": "zz-po"},
           {"zone": "Gate", "sensor": "zz-cam"}, {"zone": "Gate", "sensor": "b-cam"},
           {"type": "vision.motion.detected"},
           {"type": "vision.vehicle.entered"}, {"type": "weather.observation"}, {"type": "sensor.health"},
           {"type": "contact.state"}, {"type": "sensor.zones"}, {"source": "real"}, {"source": "simulated"},
           {"limit": 7}, {"limit": 7, "order": "desc", "zone": "Gate"})
ASKED = {"/api/history": [("/api/history", f) for f in FILTERS], "/api/me": [("/api/me", None)],
         "/api/history/choices": [("/api/history/choices", {})]}


def fill(s, seed, others):
    """The same in the places that are given. `others`: beside them, at any time, a zone more on the same camera, one it
    masks now, a camera with a zone of the same name, another node with all kinds of sensors, a device that comes home,
    and an admin who deletes some of that."""
    pick, extra = random.Random(seed), random.Random(1000 + seed)
    rows, begin, end = [], pick.randrange(900, 2000), pick.randrange(100, 800)

    def store(minutes, kind, **kw):
        rows.append((minutes, lambda: s.store(kind, minutes, **kw)))

    def camera(minutes, names, **kw):
        rows.append((minutes, lambda: s.report(minutes, *names, **kw)))
    for m in range(2 * 1440, -1, -60):
        attic = ["zz-Attic"] if m > 1000 else []
        camera(m + 0.31, ["Gate", *(["zz-Yard", *attic] if others else [])])
        store(m + 0.31, "sensor.lines", zone="Kerb", points=DIAGONAL)
        if others:
            camera(m + 0.33, ["Gate"], sensor="b-cam")
            camera(m + 0.34, ["Gate", "zz-Till"], sensor="zz-cam", node="zz-po")
            store(m + 0.35, "node.status", node="zz-po", sensor="zz-po-supervisor", remote_settings=False,
                  commands_refused=0)
    for m in range(2 * 1440, -1, -5):
        if not end < m < begin:
            store(m + 0.5, "sensor.health", state="failed" if pick.random() < 0.02 else "ok")
        store(m + 0.51, "sensor.health", sensor="door", state="ok")
        if others and extra.random() < 0.9:
            store(m + 0.52, "sensor.health", sensor="b-cam", state=extra.choice(["ok", "failed"]))
            store(m + 0.53, "sensor.health", sensor="zz-cam", node="zz-po", state=extra.choice(["ok", "failed"]),
                  simulated=extra.random() < 0.1)
    for n in range(60):
        m = pick.randrange(2, 2 * 1440) + n / 1000
        what = pick.choice(["enter", "enter", "line", "door"])
        if what == "enter":
            store(m, "vision.vehicle.entered", zone="Gate", track_id=f"g{n}", simulated=pick.random() < 0.2)
        elif what == "line":
            store(m, "vision.vehicle.crossed_in", zone="Kerb")
        else:
            store(m, "contact.state", sensor="door", zone="Porch", name="door", open=pick.random() < 0.5)
    for n in range(100 if others else 0):
        m = extra.randrange(2, 2 * 1440) + 0.6 + n / 1000
        zone, sensor, node = extra.choice([("zz-Yard", "a-cam", "pi"), ("zz-Attic", "a-cam", "pi"),
                                           (None, "a-cam", "pi"), ("Gate", "b-cam", "pi"), ("Gate", "zz-cam", "zz-po"),
                                           ("zz-Till", "zz-cam", "zz-po")])
        where = {"zone": zone, "sensor": sensor, "node": node}
        store(m, *extra.choice([("vision.vehicle.entered",), ("vision.person.entered",)]), track_id=f"zz{n}", **where)
        if n % 5 == 0:
            store(m + 0.01, "vision.motion.detected", sensor="a-cam", area_fraction=0.1)
            store(m + 0.02, "weather.observation", sensor="zz-wx", node="zz-po", temp_c=5.0, raining=True)
            store(m + 0.03, "rf.band_power", sensor="zz-sdr", node="zz-po", band="ism", power_dbm=-50,
                  noise_floor_dbm=-90, occupancy=0.1)
            store(m + 0.04, "gps.fix", sensor="zz-gps", node="zz-po", fix="none")
            store(m + 0.05, "contact.state", sensor="zz-lock", zone="zz-Safe", name="lock", open=True)
            store(m + 0.06, "contact.state", sensor="door", name="door", open=True)
            store(m + 0.07, "presence.enrolled_device", sensor="zz-ble", enrollment_ref="tablet", present=True)
    for _, do in sorted(rows, key=lambda r: -r[0]):
        do()
    if others:
        s.core.audit(s.now, "privacy.forgotten", {"by": "admin", "since": format_ts(s.ago(days=1)), "until": None,
                                                  "sensor": "zz-cam", "zone": None, "removed": 3})
    cameras.update(s.core, s.now + timedelta(seconds=90))


def plain(value):
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items() if k not in ("event_id", "next")}
    return [plain(v) for v in value] if isinstance(value, list) else value


@pytest.mark.parametrize("seed", range(6))
def test_no_answer_changes_with_what_was_not_given(tmp_path, monkeypatch, seed):
    """Two installs that differ only in that, and every route that a limited account has for data."""
    now = datetime.now(UTC).replace(microsecond=0)
    stop_clock(monkeypatch, now + timedelta(seconds=10))
    given = {GATE, LINE, DOOR} | ({GONE} if seed % 3 == 2 else set())

    def answers(others):
        (tmp_path / str(others)).mkdir()
        s = Site(tmp_path / str(others), now)
        try:
            fill(s, seed, others)
            limit(s, *given)
            out, texts = {}, []
            for role in ("viewer", "operator"):
                c = s.client(role)
                for path in ASKED:
                    for url, filters in ASKED[path]:
                        r = c.get(url if filters is None else f"{url}?{query(s, **filters)}")
                        assert r.status_code == 200, r.text
                        out[role, url, json.dumps(filters)] = plain(r.json())
                        if role == "viewer":
                            texts.append((url, filters, f"{dict(r.headers)} {plain(r.json())}"))
            return out, texts
        finally:
            s.core.close()
    (with_, texts), (without, _) = answers(True), answers(False)
    assert [k for k in with_ if k[0] == "viewer" and with_[k] != without[k]] == []
    assert [(url, filters) for url, filters, text in texts if "zz" in text] == []
    # and it is not empty, nor would another account have been told the same
    page = with_["viewer", "/api/history", "{}"]
    assert {(e["node_id"], e["sensor_id"], e["zone"]) for e in page["events"]} == {GATE, LINE, DOOR}
    assert page["total"] == len(page["events"]) and page["coverage"]["gaps"], "the outage of its camera is told"
    assert with_["operator", "/api/history", "{}"] != without["operator", "/api/history", "{}"]
    assert with_["viewer", "/api/me", "null"]["places"]["given"] == len(given)
    assert len(with_["viewer", "/api/me", "null"]["places"]["shown"]) == 3


def test_the_comparison_has_every_route_that_shows_data():
    """A route opened to limited accounts later is not compared until somebody adds it here."""
    assert {path for (_, path), kind in LIMITED.items() if kind == "filtered"} == set(ASKED)


def test_no_answer_has_a_name_that_was_not_given(site):
    """Of any GET route, open or refused."""
    fill(site, 1, True)
    limit(site, GATE)
    c = site.client("viewer")
    for r in site.app.routes:
        if "GET" not in getattr(r, "methods", ()) or not r.path.startswith("/api/"):
            continue
        url = URLS.get(r.path, r.path)
        if r.path in ASKED and r.path != "/api/me":
            url = f"{r.path}?{query(site)}"
        got = c.get(url)
        text = f"{dict(got.headers)} {plain(got.json())}"
        assert got.status_code in (200, 403), (url, text)
        for name in ("zz", "b-cam", "Kerb", "Porch", "door"):
            assert name not in text, (url, name)


def test_a_viewer_who_is_shown_the_same_zones_is_told_more(site):
    site.report(5, "Gate")
    site.visit(4, "Gate", "t1")
    site.store("vision.motion.detected", 3, area_fraction=0.1)
    AuthStore(site.auth).set_user("guest", PW, "viewer", limited=True)
    limit(site, GATE, name="guest")
    from fastapi.testclient import TestClient
    guest = TestClient(site.app, base_url="http://localhost")
    assert guest.post("/api/login", json={"username": "guest", "password": PW}, headers=H).status_code == 200
    totals = [c.get(f"/api/history?{query(site)}").json()["total"] for c in (site.client("viewer"), guest)]
    assert totals == [3, 2]
    assert Places((GATE,)) != (GATE,) and len({Places((GATE,)), (GATE,)}) == 2, "a cache keeps them apart"
    assert "places" not in site.client("viewer").get("/api/me").json()


def test_only_what_was_seen_or_a_contact_counts_in_a_place(site):
    """An adapter can put the name of a zone on anything."""
    site.report(5, "Gate")
    site.visit(4, "Gate", "t1")
    site.store("weather.observation", 3, zone="Gate", temp_c=5.0)
    site.store("sensor.health", 3, zone="Gate", state="ok")
    limit(site, GATE)
    c = site.client("viewer")
    assert c.get(f"/api/history?{query(site)}").json()["total"] == 2
    assert {t["name"] for t in c.get(f"/api/history/choices?{query(site)}").json()["types"]} == {
        "vision.vehicle.entered", "vision.vehicle.exited"}


def test_without_a_place_nothing_is_shown(site):
    site.report(5, "Gate")
    site.visit(4, "Gate", "t1")
    site.store("vision.motion.detected", 3, area_fraction=0.1)
    limit(site)
    c = site.client("viewer")
    page = c.get(f"/api/history?{query(site)}").json()
    assert (page["events"], page["total"], page["coverage"]["sensors"]) == ([], 0, [])
    assert page["coverage"]["state"] != "watched"
    assert c.get(f"/api/history/choices?{query(site)}").json() == {
        "types": [], "zones": [], "nodes": [], "sensors": [], "limited": True}
    assert c.get("/api/me").json()["places"] == {"given": 0, "shown": []}
    assert _in_zones(Places(())) == (" AND 1=0", [])


def test_a_place_that_cannot_be_shown_makes_the_list_uncertain(site):
    """Masked, renamed or removed: what was seen there is not shown, and the list does not look complete. It is shown
    again as soon as viewers are, without anybody giving it again."""
    def watched(minutes, *zones):
        for m in minutes:
            site.report(m, *zones)
            site.ok(m)
    watched(range(300, 195, -5), "Gate", "Pool")
    site.visit(250, "Pool", "t1")
    watched(range(195, -1, -5), "Gate")
    cameras.update(site.core, site.now + timedelta(seconds=90))
    limit(site, GATE, GONE)
    c = site.client("viewer")

    def state(**kw):
        span = {"since": format_ts(site.ago(minutes=280)), "until": format_ts(site.ago(minutes=10))}
        got = c.get(f"/api/history?{query(site, **span, **kw)}").json()
        return got["coverage"]["state"], got["coverage"]["unknown_s"], got["total"]
    assert state() == state(zone="Pool") == ("unknown", 270 * 60, 0)
    assert state(node="pi")[0] == state(sensor="a-cam")[0] == "unknown"
    assert state(zone="Gate") == ("watched", 0, 0)
    assert c.get("/api/me").json()["places"] == {
        "given": 2, "shown": [{"node_id": "pi", "sensor_id": "a-cam", "place": "Gate"}]}


def test_a_full_list_of_cameras_matters_only_for_its_own(site, monkeypatch):
    for m in range(60, -1, -5):
        site.report(m, "Gate")
        site.ok(m)
    cameras.update(site.core, site.now + timedelta(seconds=90))
    limit(site, GATE)
    c, span = site.client("viewer"), {"since": format_ts(site.ago(minutes=50)), "until": format_ts(site.ago(minutes=5))}

    def state():
        return c.get(f"/api/history?{query(site, **span)}").json()["coverage"]["state"]
    load = cameras.load
    monkeypatch.setattr(cameras, "load", lambda core: {**load(core), "full": True})
    assert state() == "watched"
    monkeypatch.setattr(cameras, "load", lambda core: {"cameras": [], "full": True})
    assert state() == "unknown", "its camera is one of those that found no room"


def test_an_old_cursor_does_not_continue_with_other_places(site):
    site.report(5, "Gate", "Yard")
    for n in range(4):
        site.visit(4, "Gate", f"t{n}")
    limit(site, GATE)
    url = f"/api/history?{query(site, limit=2)}"
    cursor = site.client("viewer").get(url).json()["next"]
    assert site.client("viewer").get(f"{url}&cursor={cursor}").status_code == 200
    limit(site, ("pi", "a-cam", "Yard"))
    assert site.client("viewer").get(f"{url}&cursor={cursor}").status_code == 422


# -- the account ---------------------------------------------------------------------------------------------------
def limits(accounts):
    return Limits(accounts.auth)


def test_limited_and_back_with_the_same_password(accounts):
    page, before = accounts.login("vic").client, accounts.rows("users")
    assert limits(accounts).change("vic", [GATE, DOOR]) == (True, {GATE, DOOR}, set())
    assert not works(page), "what is on the screen ends"
    assert accounts.rows("users") != before
    page = accounts.login("vic").client
    assert works(page) and page.cookies["sw_session"].startswith("lim.")
    assert page.get("/api/summary").status_code == 403
    assert accounts.login("vic", password="another password").status_code == 401
    assert limits(accounts).change("vic", [GATE, LINE], [DOOR, GONE]) == (False, {LINE}, {DOOR})
    assert not works(page) and accounts.auth.places_of("vic") == {GATE, LINE}
    page = accounts.login("vic").client
    assert limits(accounts).lift("vic") is True and limits(accounts).lift("vic") is False
    assert not works(page) and accounts.rows("users") == before, "byte for byte"
    assert accounts.rows("limited") == accounts.rows("places") == []
    page = accounts.login("vic").client
    assert page.get("/api/summary").status_code == 200 and "." not in page.cookies["sw_session"]


def test_what_an_older_version_looks_for_is_not_there(accounts):
    """The same as with its code below, for a checkout without the history."""
    def sees():
        [(salt, stored)] = [row[2:] for row in accounts.rows("users") if row[0] == "vic"]
        token = accounts.login("vic").client.cookies["sw_session"]
        key = hashlib.sha256(token.encode()).hexdigest()
        return (stored == hashlib.scrypt(PW.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32),
                key in {row[0] for row in accounts.rows("sessions")})
    assert sees() == (True, True)
    limits(accounts).change("vic", [GATE])
    assert sees() == (False, False)


def test_a_new_password_keeps_the_limit(accounts):
    limits(accounts).change("vic", [GATE])
    page = accounts.login("vic").client
    accounts.auth.set_user("vic", PW + "2", "viewer")
    assert not works(page) and accounts.login("vic").status_code == 401
    page = accounts.login("vic", password=PW + "2").client
    assert works(page) and page.get("/api/summary").status_code == 403
    assert accounts.auth.places_of("vic") == {GATE}
    assert limits(accounts).lift("vic")
    assert accounts.login("vic", password=PW + "2").client.get("/api/summary").status_code == 200


def test_only_viewers_can_be_limited(accounts):
    before = accounts.rows("users")
    for name in ("ada", "olga", "nobody"):
        with pytest.raises(ValueError):
            limits(accounts).change(name, [GATE])
    limits(accounts).change("vic", [GATE])
    sealed = accounts.rows("users")
    for role in ("operator", "admin"):
        with pytest.raises(ValueError, match="take the limit away"):
            accounts.auth.set_user("vic", PW + "2", role)
        with pytest.raises(ValueError):
            accounts.auth.set_user("new", PW, role, limited=True)
    assert accounts.rows("users") == sealed and accounts.login("vic").status_code == 200
    assert sealed[:-1] == before[:-1] and accounts.rows("limited") == [("vic", before[-1][2])]


@pytest.mark.parametrize("by", ["this version", "an older one"])
def test_an_account_of_the_same_name_starts_without_them(accounts, by):
    limits(accounts).change("vic", [GATE])
    if by == "this version":
        accounts.auth.delete_user("vic")
        assert accounts.rows("limited") == accounts.rows("places") == []
    else:  # it leaves what it does not know
        accounts.run("DELETE FROM users WHERE name='vic'")
        assert limits(accounts).lift("vic") is False
    accounts.auth.set_user("vic", PW, "viewer")
    assert accounts.rows("limited") == accounts.rows("places") == []
    assert accounts.login("vic").client.get("/api/summary").status_code == 200


def test_limited_from_its_first_moment(accounts):
    accounts.auth.set_user("new", PW, "viewer", limited=True)
    assert accounts.auth.places_of("new") == frozenset()
    page = accounts.login("new").client
    assert works(page) and page.get("/api/summary").status_code == 403


def test_the_second_step_of_a_limited_account(accounts):
    limits(accounts).change("vic", [GATE])
    page, key, codes = accounts.turn_on("vic")
    assert works(page) and page.get("/api/summary").status_code == 403
    assert accounts.login("vic").json()["need"] == "code"
    assert works(accounts.login("vic", accounts.code(key)).client)
    page = accounts.login("vic", codes[0]).client
    assert works(page) and page.cookies["sw_session"].startswith("lim.")
    more = page.post("/api/account/recovery-codes", json={"password": PW, "code": accounts.next_code(key)}, headers=H)
    assert len(more.json()["codes"]) == 8
    limits(accounts).lift("vic")  # which leaves the second step on
    assert accounts.login("vic").json()["need"] == "code"
    page = accounts.login("vic", more.json()["codes"][0]).client
    assert page.get("/api/summary").status_code == 200
    limits(accounts).change("vic", [GATE])
    assert accounts.login("vic").json()["need"] == "code"
    SecondStep(accounts.auth).set_rule("everyone")
    accounts.auth.set_user("new", PW, "viewer", limited=True)
    begun = accounts.login("new").json()
    done = accounts.login("new", accounts.code(begun["key"]))
    assert done.status_code == 200 and works(done.client), "the step that the rule asks for"


def test_a_session_counts_only_if_it_is_of_the_kind_the_account_is(accounts):
    """One opened while an admin limits the account, or takes the limit away, just then."""
    accounts.auth.attempt("ip", "vic")
    token = accounts.auth.login("vic", PW, "ip")
    rows = accounts.rows("sessions")
    limits(accounts).change("vic", [GATE])
    accounts.run("INSERT INTO sessions VALUES (?,?,?)", *rows[-1])
    assert accounts.auth.session(token) is None
    accounts.run("DELETE FROM sessions")
    token = accounts.auth.login("vic", PW, "ip")
    rows = accounts.rows("sessions")
    assert accounts.auth.session(token) == ("vic", "viewer")
    limits(accounts).lift("vic")
    accounts.run("INSERT INTO sessions VALUES (?,?,?)", *rows[-1])
    assert accounts.auth.session(token) is None


@pytest.mark.parametrize("table", ["limited", "places", "users", "sessions"])
def test_all_of_a_change_or_nothing(accounts, table):
    page = accounts.login("vic").client
    before = [accounts.rows(t) for t in ("users", "limited", "places", "sessions")]
    what = {"users": "UPDATE", "sessions": "DELETE"}.get(table, "INSERT")
    accounts.run(f"CREATE TRIGGER cut BEFORE {what} ON {table} BEGIN SELECT RAISE(ABORT, 'cut'); END")
    with pytest.raises(sqlite3.Error):
        limits(accounts).change("vic", [GATE])
    assert [accounts.rows(t) for t in ("users", "limited", "places", "sessions")] == before and works(page)
    accounts.run("DROP TRIGGER cut")
    limits(accounts).change("vic", [GATE])
    page = accounts.login("vic").client
    before = [accounts.rows(t) for t in ("users", "limited", "places", "sessions")]
    what = "UPDATE" if table == "users" else "DELETE"
    accounts.run(f"CREATE TRIGGER cut BEFORE {what} ON {table} BEGIN SELECT RAISE(ABORT, 'cut'); END")
    with pytest.raises(sqlite3.Error):
        limits(accounts).lift("vic")
    assert [accounts.rows(t) for t in ("users", "limited", "places", "sessions")] == before and works(page)


def test_two_commands_at_once(accounts):
    """The hash is inverted once, and no place is lost."""
    failed = []

    def job(n):
        try:
            Limits(AuthStore(accounts.file)).change("vic", [("pi", "a-cam", f"z{n}")])
        except Exception as exc:  # noqa: BLE001
            failed.append(exc)
    threads = [threading.Thread(target=job, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert failed == [] and len(accounts.auth.places_of("vic")) == 8
    assert accounts.login("vic").status_code == 200


@pytest.mark.parametrize("way", ["change", "lift"])
def test_a_second_command_waits_for_the_first(accounts, monkeypatch, way):
    """It comes just after the first one has read the account. Without a lock the hash would be inverted twice, or an
    old hash be stored beside the salt of a new password, and nobody could sign in."""
    first, second, late = limits(accounts), Limits(AuthStore(accounts.file)), []
    if way == "lift":
        first.change("vic", [GATE])

    def other():
        if way == "lift":
            second.auth.set_user("vic", PW + "2", "viewer")
        else:
            second.change("vic", [LINE])

    def cut_in(real):
        def do(*args):
            got = real(*args)
            if not late:
                late.append(threading.Thread(target=other))
                late[0].start()
                late[0].join(0.5)
            return got
        return do
    if way == "lift":
        monkeypatch.setattr(places, "seal", cut_in(places.seal))
        assert first.lift("vic")
    else:
        monkeypatch.setattr(first.auth, "places_of", cut_in(first.auth.places_of))
        first.change("vic", [GATE])
        monkeypatch.undo()
    late[0].join()
    assert accounts.auth.places_of("vic") == (None if way == "lift" else {GATE, LINE})
    assert accounts.auth.confirm("vic", PW + "2" * (way == "lift"), "test")


def test_the_admin_sees_who_is_limited(accounts):
    limits(accounts).change("vic", [GATE, LINE])
    accounts.auth.set_user("new", PW, "viewer", limited=True)
    listed = accounts.login("ada").client.get("/api/accounts").json()["accounts"]
    assert {a["name"]: a.get("places") for a in listed} == {"ada": None, "bob": None, "olga": None, "vic": 2, "new": 0}


# -- older versions, copies ------------------------------------------------------------------------------------------
@pytest.fixture(params=["9d9e966", RELEASED], ids=["the one before", "released"])
def older(request, tmp_path):
    """Runs the code of a version that knows no limits."""
    known = subprocess.run(["git", "cat-file", "-e", f"{request.param}^{{commit}}"], cwd=ROOT, capture_output=True)
    if known.returncode:
        pytest.skip("needs the history of the repository")
    out = tmp_path / "older"
    out.mkdir()
    tree = subprocess.run(["git", "archive", request.param, "apps", "packages", "scripts"], cwd=ROOT, check=True,
                          capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(out)], input=tree, check=True)
    path = os.pathsep.join(str(out / p) for p in ("apps/api", "apps/core", "packages/analytics",
                                                  "packages/event-schema", "packages/plugin-sdk"))

    def run(*args, **kw):
        done = subprocess.run([sys.executable, *map(str, args)], cwd=out, env={**os.environ, "PYTHONPATH": path},
                              capture_output=True, text=True, timeout=120, **kw)
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout
    run.scripts = out / "scripts"
    return run


TRY = """
import sys
from signalweave_api.auth import AuthStore
s = AuthStore(sys.argv[1])
assert s.attempt("ip", sys.argv[2])
print([s.login(sys.argv[2], sys.argv[3], "ip") is not None, s.session(sys.argv[4])])
"""


def test_an_older_version_does_not_let_a_limited_account_in(accounts, tmp_path, monkeypatch, older, snapshot_tool):  # noqa: F811
    monkeypatch.undo()  # the real clock: the other version has it too
    limits(accounts).change("vic", [GATE])
    page = accounts.login("vic").client
    token, ada = page.cookies["sw_session"], accounts.login("ada").client.cookies["sw_session"]
    assert older("-c", TRY, accounts.file, "vic", PW, token).strip() == "[False, None]"
    assert older("-c", TRY, accounts.file, "ada", PW, ada).strip() == "[True, ('ada', 'admin')]", "the others go on"
    assert works(page), "and here it goes on as before"
    copy = tmp_path / "theirs.db"
    assert older(older.scripts / "core_snapshot.py", "backup", accounts.file, copy, "--accounts").startswith("4 acc")
    assert AuthStore(str(copy)).places_of("vic") == {GATE}, "its check takes the file, so a rollback keeps the limit"
    script = su.LIMITS_LOST.replace("/data/auth.db", accounts.file)
    assert older("-c", script).strip() == "1"

    # a new password there: an ordinary viewer there, and shut here until somebody decides
    older("-m", "signalweave_api.users", "add", "vic", "--db", accounts.file, input=f"{PW}2\n")
    assert older("-c", TRY, accounts.file, "vic", PW + "2", token).strip() == "[True, None]"
    assert accounts.login("vic").status_code == accounts.login("vic", password=PW + "2").status_code == 401
    accounts.run("DELETE FROM failures")
    accounts.auth.set_user("vic", PW + "3", "viewer")
    assert accounts.login("vic", password=PW + "3").client.get("/api/summary").status_code == 403
    older("-m", "signalweave_api.users", "add", "vic", "--db", accounts.file, input=f"{PW}4\n")
    assert limits(accounts).lift("vic")
    assert accounts.login("vic", password=PW + "4").client.get("/api/summary").status_code == 200


def test_accounts_of_an_older_version_are_not_limited(tmp_path, older, snapshot_tool):  # noqa: F811
    file = tmp_path / "their.db"
    older("-m", "signalweave_api.users", "add", "vic", "--db", file, input=f"{PW}\n")
    assert snapshot_tool.snapshot(file, tmp_path / "copy.db", accounts=True)[:2] == (1, 0)
    assert older("-c", su.LIMITS_LOST.replace("/data/auth.db", str(file))).strip() == "0"
    store = AuthStore(str(file))
    assert store.places_of("vic") is None and store.attempt("ip", "vic")
    assert store.session(store.login("vic", PW, "ip")) == ("vic", "viewer")


def test_a_copy_has_the_limits_and_its_digest_too(accounts, tmp_path, snapshot_tool):  # noqa: F811
    def digest():
        return snapshot_tool.snapshot(Path(accounts.file), accounts=True)[2]
    seen = [digest()]
    for given in ([], [GATE], [LINE]):
        limits(accounts).change("vic", given)
        seen.append(digest())
    assert len(set(seen)) == 4
    copy = tmp_path / "copy.db"
    snapshot_tool.snapshot(Path(accounts.file), copy, accounts=True)
    assert AuthStore(str(copy)).places_of("vic") == {GATE, LINE}
    script = su.LIMITS_LOST.replace("/data/auth.db", accounts.file)
    assert subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env={
        **os.environ, "PYTHONPATH": str(ROOT / "apps/api")}).stdout.strip() == "0", "this version knows them"


@pytest.mark.parametrize("damage", ["DELETE FROM limited", "UPDATE limited SET salt='text'",
                                    "ALTER TABLE places ADD COLUMN more", "DROP TABLE limited"])
def test_a_copy_whose_limits_are_not_usable_is_refused(accounts, snapshot_tool, damage):  # noqa: F811
    limits(accounts).change("vic", [GATE])
    accounts.run(damage)
    with pytest.raises(snapshot_tool.Refused):
        snapshot_tool.snapshot(Path(accounts.file), accounts=True)
    if damage.startswith("DELETE"):
        assert accounts.login("vic").status_code == 401, "the hash is still inverted"


# -- the command -----------------------------------------------------------------------------------------------------
COMMAND = pytest.mark.sqlite_only("the command looks for the file of the events database")


@pytest.fixture
def run(site, monkeypatch, capsys):
    site.report(5, "Gate", "Yard")
    site.store("sensor.lines", 5, zone="Kerb", points=DIAGONAL)

    def command(*args, core=site.db, fails=False, password=None):
        monkeypatch.setattr(sys, "argv", ["users", *args, "--db", site.auth, "--core-db", core])
        if password:
            monkeypatch.setattr(sys, "stdin", io.StringIO(password + "\n"))
        if fails:
            with pytest.raises(SystemExit) as exc:
                users.main()
            assert exc.value.code
            out = capsys.readouterr()
            return f"{exc.value.code} {out.out} {out.err}"
        users.main()
        return capsys.readouterr().out
    return command


def audited(site):
    return [(k, d) for _, k, d in site.core.audit_log(100) if k.startswith("account.")]


BY = {"by": "a command on the server"}


@COMMAND
def test_places_are_given_and_taken_on_the_server(site, run):
    said = run("places", "viewer")
    assert "viewer is not limited" in said and "  pi  a-cam  Gate" in said and audited(site) == []
    said = run("places", "viewer", "--add", *GATE, "--add", *LINE)
    assert "signed out" in said and "has a record" in said
    sees, rest = said.split("Not given:")
    assert "  pi  a-cam  Gate\n  pi  a-cam  Kerb\n" in sees and rest.strip() == "pi  a-cam  Yard"
    assert "Kerb" not in run("places", "viewer", "--remove", *LINE).split("Not given:")[0]
    run("places", "viewer", "--add", *GATE)  # it has that
    assert audited(site) == [
        ("account.limited", {"user": "viewer", **BY}),
        ("account.places", {"user": "viewer", "added": ["pi/a-cam/Gate", "pi/a-cam/Kerb"], **BY}),
        ("account.places", {"user": "viewer", "taken": ["pi/a-cam/Kerb"], **BY})]
    assert "is not limited" in run("places", "operator", fails=False)
    assert "sees all that viewers see" in run("places", "viewer", "--unlimited")
    assert audited(site)[-1] == ("account.unlimited", {"user": "viewer", **BY})
    assert "not limited" in run("places", "viewer", "--unlimited", fails=True)


@COMMAND
def test_only_what_viewers_are_shown_can_be_given(site, run):
    said = run("places", "viewer", "--add", "pi", "a-cam", "Gaet", "--add", *GATE, fails=True)
    assert "Nothing was changed" in said and "Gaet" in said and "  pi  a-cam  Yard" in said
    said = run("places", "viewer", "--add", *GATE, core="/nowhere/core.db", fails=True)
    assert "could not be read" in said and AuthStore(site.auth).places_of("viewer") is None
    assert "only a viewer" in run("places", "admin", "--limited", fails=True)
    assert "no account" in run("places", "ghost", fails=True)
    assert "goes alone" in run("places", "viewer", "--unlimited", "--limited", fails=True)
    for more in (["--unlimited"], ["--add", *GATE], ["--remove", *GATE]):
        run("add", "viewer", *more, fails=True)
    run("delete", "viewer", "--limited", fails=True)
    assert audited(site) == [] and AuthStore(site.auth).places_of("viewer") is None
    run("places", "viewer", "--add", *GATE)
    said = run("places", "viewer", "--remove", *GATE, core="/nowhere/core.db")
    assert "  none" in said and "not in the audit log" in said, "to take away needs no events database"
    run("places", "viewer", "--add", "pi", "a-cam", "Yard")
    site.report(1, "Gate")
    assert "not shown to any viewer now:\n  pi  a-cam  Yard" in run("places", "viewer")


@COMMAND
def test_accounts_made_and_deleted_are_in_the_audit_log(site, run):
    assert "role viewer, sees only the places it is given" in run("add", "guest", "--limited", password=PW)
    assert AuthStore(site.auth).places_of("guest") == frozenset()
    run("add", "guest", password=PW + "2")
    assert "take the limit away first" in run("add", "guest", "--role", "admin", password=PW, fails=True)
    run("delete", "guest")
    assert "no account of this name" in run("delete", "guest", fails=True)
    assert audited(site) == [
        ("account.added", {"user": "guest", "role": "viewer", "limited": True, **BY}),
        ("account.password", {"user": "guest", "role": "viewer", **BY}), ("account.deleted", {"user": "guest", **BY})]

