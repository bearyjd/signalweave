"""Accounts that see only the places they were given (ADR-0041): nothing else in any answer, no figure from which it
follows, and no way in with an older version. Which routes such an account has at all: tests/test_route_roles.py."""
import csv
import hashlib
import io
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import threading
from base64 import urlsafe_b64decode
from datetime import datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api import places, tokens, users
from signalweave_api.auth import EVERYWHERE, AuthStore
from signalweave_api.secondstep import SecondStep
from signalweave_api.tokens import Tokens
from signalweave_core import cameras
from signalweave_core.alertrules import AlertRules
from signalweave_core.attention import Attention
from signalweave_core.coverage import COUNTED, Scope, _Reader, coverage
from signalweave_core.privacy_surface import forget, forget_count
from signalweave_core.service import Places, _in_zones
from signalweave_events import format_ts
from test_api_tokens import PLACE_READS, RELEASED, TOKEN_READS, released, snapshot_tool  # noqa: F401 - fixtures
from test_route_roles import LIMITED, URLS
from test_second_step import Site as Accounts
from test_second_step import clock, master, works  # noqa: F401 - fixtures
from test_server_upkeep import su
from test_viewer_zones import PW, SQUARE, UTC, H, Site, stop_clock


class Limits(places.Limits):
    """For what is not about which places can be given: here every one can."""
    def change(self, name, add=(), remove=(), **more):
        add = set(add)
        return super().change(name, add, remove, **{"shown": add, **more})


ROOT = Path(__file__).resolve().parents[1]
GATE, LINE, DOOR = ("pi", "a-cam", "Gate"), ("pi", "a-cam", "Kerb"), ("pi", "door", "Porch")
GONE = ("pi", "a-cam", "Pool")
EYE = ("pi", "eye", "Kerb")  # of a sensor that never says what it is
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


def token_client(site, *places, events=True):
    """A tool with a token that is limited to these places (ADR-0033). No account of the site is limited by that."""
    of = Tokens(AuthStore(site.auth))
    made = of.make(f"tool {len(of.listed())}", "viewer", events, 7, of.maker("admin"), lambda _: None, places=places)
    return TestClient(site.app, base_url="http://localhost", raise_server_exceptions=False,
                      headers={"authorization": f"Bearer {made['token']}"})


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
TYPES = ("type=vision.vehicle.entered", "type=contact.state", "type=weather.observation", "type=sensor.health",
         "type=sensor.adapter", "type=audit.privacy_drop",
         "type=sensor.health&limit=300&skip_states=ok,disabled&keep=50")
SOURCES = ("", "&source=real", "&source=simulated")
FIGURES = {
    "/api/events": ["", "?limit=1000", "?limit=40&prefix=vision.", "?prefix=sensor.", "?prefix=node.",
                    *(f"?{t}" for t in TYPES)],
    "/api/summary": [*(f"?days={days}{source}" for days in (1, 2, 90) for source in SOURCES),
                     "?days=3&tz=Asia/Kolkata", "?days=9&tz=America/New_York"],
    "/api/digest": [*(f"?hours={hours}{source}" for hours in (24, 72) for source in SOURCES), "?tz=Asia/Kolkata"],
    "/api/progress": [f"?days={days}{source}" for days in (7, 90) for source in SOURCES],
    "/api/first-run": [""],
    "/api/alerts": [""],
    "/api/alerts/history": ["?days=1", "?days=7"],
    "/api/report": [f"?since={{first}}&until={{last}}&by={by}&source={source}{tz}" for by in ("day", "week")
                    for source in ("real", "simulated") for tz in ("", "&tz=Asia/Kolkata")]}
ASKED = {"/api/history": [("/api/history", f) for f in FILTERS], "/api/me": [("/api/me", None)],
         "/api/history/choices": [("/api/history/choices", {})],
         **{path: [(path + how, None) for how in ways] for path, ways in FIGURES.items()}}


def address(site, url, filters=None):
    if filters is not None:
        return f"{url}?{query(site, **filters)}"
    days = {"{first}": site.ago(days=4), "{last}": site.ago(days=-1)}
    return re.sub(r"\{(first|last)\}", lambda m: f"{days[m[0]]:%Y-%m-%d}", url)


def said(answer):
    """All of it: what it says, with the file that it is, and the headers."""
    csv = answer.headers["content-type"].startswith("text/csv")
    return dict(answer.headers), answer.text if csv else plain(answer.json())


REDRAWN = [0.2, 0.2, 0.8, 0.2, 0.8, 0.8]
GIVEN = ({GATE, LINE, DOOR}, {GATE, LINE}, {GATE, LINE, DOOR, GONE}, {DOOR})  # by the seed
PART = ({DOOR}, {LINE}, {GATE, DOOR}, {DOOR})  # some of the same, for another account
FOREIGN = ("weather.", "gps.", "rf.", "wireless.", "presence.", "audit.", "node.")


def alert_rule(n, type_, zone=None, **more):
    """About all day, with a cooldown of a day, so that all of the last day is in a banner."""
    return {"id": f"{n:016x}", "kind": "activity", "type": type_, "zone": zone, "days": list(range(7)), "start": 0,
            "end": 0, "source": "all", "cooldown": 1440, "enabled": True, **more}


def save_rules(s, *rules):
    """As operators would have saved them, with ids that are the same on every install."""
    with s.core.db:
        s.core.db.execute(s.core.storage.upsert_setting_sql, ("alert_rules", json.dumps(
            {"rules": list(rules), "quiet": None})))


SYSTEM = {"kind": "system", "level": "all", "cooldown": 1440, "enabled": True}
ENTERED, CROSSED_IN, CONTACT = "vision.vehicle.entered", "vision.vehicle.crossed_in", "contact.state"
# anywhere, at names that may be given, at names that never are, and of the kinds that a limited account is not told of
RULES = [alert_rule(n, *what) for n, what in enumerate([
    (ENTERED,), (ENTERED, "Gate"), (ENTERED, "Kerb"), (ENTERED, "zz-Yard"), (CROSSED_IN,), (CROSSED_IN, "Gate"),
    (CROSSED_IN, "Kerb"), (CROSSED_IN, "zz-Line"), (CONTACT,), (CONTACT, "Porch"), (CONTACT, "zz-Safe"),
    ("vision.motion.detected",), ("presence.enrolled_device",)])] + [
    alert_rule(20, ENTERED, source="real"), alert_rule(21, "vision.vehicle.exited", "Gate", enabled=False),
    {"id": f"{30:016x}", **SYSTEM}, {"id": f"{31:016x}", **SYSTEM, "level": "error"}]


def fill(s, seed, others, given=GIVEN[0]):
    """The same in the places that are given. `others`: beside them, at any time, more zones and lines on the same
    camera, one it masks now, cameras with zones of the same name, another node with the same names of sensors and all
    other kinds, one that was removed, a node that was forgotten, a device that comes home, and an admin who deletes
    some of that. Things arrive late, the node's clock is wrong for a while, and zones are redrawn."""
    pick, extra = random.Random(seed), random.Random(1000 + seed)
    rows = []  # (when it arrives, in minutes before now, what)
    begin, end = pick.randrange(900, 2000), 0 if seed % 2 else pick.randrange(100, 800)
    turns = random.Random(2000 + seed)  # "Kerb" and "Gate" are lines and zones by turns, or masked for some hours
    turned = {name: sorted(turns.sample(range(60, 2880), turns.choice([0, 1, 1, 2]))) for name in ("Gate", "Kerb")}
    masked = {name: turns.randrange(700, 2700) if turns.random() < 0.4 else None for name in ("Gate", "Kerb")}
    hides = {name: extra.randrange(300, 2700) for name in ("Gate", "Kerb")}

    def kind(name, m):  # what it is `m` minutes ago: at the end the gate is a zone and the kerb a line
        return ("zone", "line")[((name == "Kerb") + sum(m > at for at in turned[name])) % 2]

    def there(name, m):
        return masked[name] is None or not masked[name] - 200 < m <= masked[name]
    ahead = {"pi": pick.randrange(2100, 2400) if seed % 3 == 0 else None, "zz-po": extra.randrange(300, 2400)}

    def stamped(minutes, node):  # an hour and a half in which the clock is 40 minutes ahead
        return minutes - 40 if ahead.get(node) and ahead[node] - 90 < minutes < ahead[node] else minutes

    def store(minutes, kind, late=0, node="pi", **kw):
        stamp, came = stamped(minutes, node), max(0, minutes - late)
        rows.append((came, lambda: s.store(kind, stamp, arrived=came, node=node, **kw)))

    def camera(minutes, zones, lines=(), node="pi", sensor="a-cam", version="1", **kw):
        where = {"node": node, "sensor": sensor, **kw}
        store(minutes, "sensor.adapter", adapter="yolo", version=version, synthetic=False, vision_events=True,
              vehicle_events=True, **where)
        for zone, polygon in zones:
            store(minutes, "sensor.zones", zone=zone, polygon=polygon, **where)
        store(minutes, "sensor.lines", count=len(lines), **where)
        for line in lines:
            store(minutes, "sensor.lines", zone=line, points=DIAGONAL, **where)
        store(minutes, "sensor.option", option="day", adapter="camera", synthetic=False,
              chosen=minutes < begin, fallback=False, **where)
        store(minutes, "sensor.view", for_s=60, view=(pick if (node, sensor) == GATE[:2] else extra).choice(
            ["ok", "ok", "dark", "blocked"]), **where)

    def does(minutes, what):
        rows.append((minutes, what))
    for m in range(2 * 1440, -1, -60):
        mine = {what: [name for name in ("Gate", "Kerb") if kind(name, m) == what and there(name, m)]
                for what in ("zone", "line")}
        hidden = [("zz-Yard", REDRAWN if m < 900 else SQUARE), *([("zz-Attic", SQUARE)] if m > 1000 else []),
                  *([("zz-Line", SQUARE)] if m > hides["Gate"] else [])]
        camera(m + 0.31, [*((name, REDRAWN if m < 1700 else SQUARE) for name in mine["zone"]),
                          *(hidden if others else [])],
               [*mine["line"], *(["zz-Line"] if others and m <= hides["Gate"] else [])],
               version="1" if m > 600 else "2")
        if others:
            camera(m + 0.33, *(([("Gate", SQUARE), ("Kerb", SQUARE)], []) if m > hides["Kerb"] else (
                [("Gate", SQUARE)], ["Kerb"])), sensor="b-cam")
            camera(m + 0.34, [("Gate", SQUARE), ("zz-Till", SQUARE)], sensor="zz-cam", node="zz-po")
            camera(m + 0.35, [("Gate", SQUARE), ("zz-Yard", SQUARE)], ["Kerb", "zz-Line"], node="zz-po")
            if m > 1900:
                camera(m + 0.36, [("Gate", SQUARE)], sensor="zz-old", node="zz-po")
                camera(m + 0.37, [("Gate", SQUARE)], node="zz-gone")
            store(m + 0.38, "node.status", node="zz-po", sensor="zz-po-supervisor", remote_settings=False,
                  commands_refused=0)
        if m % 360 == 0:
            does(m + 0.1, lambda m=m: cameras.update(s.core, s.ago(minutes=m)))
    first, last = turns.randrange(200, 2880), turns.choice([-1, 0, turns.randrange(100, 200)])
    swaps = turns.sample(range(60, first), turns.choice([0, 1, 1, 2]))
    # one of the two has it masked from the start, or from before what is still stored, to some time before it turns
    hidden_to = extra.randrange(lo, first) if first > (lo := max([last, *swaps]) + 120) else first
    for m in range(first // 5 * 5, -1, -5):
        store(m + 0.53, "sensor.health", sensor="eye", state="ok")
        if m % 60 == 0:
            line = sum(m > at for at in swaps) % 2 == 1
            if not others or m <= hidden_to:
                store(m + 0.54, "sensor.lines" if line else "sensor.zones", sensor="eye",
                      zone="Kerb" if m > last else "Other", **({"points": DIAGONAL} if line else {"polygon": SQUARE}))
            if others:  # one more name in the same description, that turns at another time
                store(m + 0.54, "sensor.lines" if m > hides["Kerb"] else "sensor.zones", sensor="eye", zone="zz-Eye",
                      **({"points": DIAGONAL} if m > hides["Kerb"] else {"polygon": SQUARE}))
    for m in (first - 2, first // 2, last + 30) if seed % 16 > 7 or seed % 8 == 5 else ():
        store(m, "vision.vehicle.entered", sensor="eye", zone="Kerb", track_id=f"eye{m}")
    for n in range(extra.choice([0, 2, 9]) if others else 0):
        what = extra.choice([("weather.observation", {"temp_c": 5.0}),
                             ("vision.motion.detected", {"area_fraction": 0.1}),
                             ("contact.state", {"zone": "zz-Safe", "name": "lock", "open": True})])
        store(extra.randrange(1, first) + 0.55 + n / 1000, what[0], sensor="eye", **what[1])
    for m in range(2 * 1440, -1, -5):
        if not end < m < begin:
            store(m + 0.5, "sensor.health", state="failed" if pick.random() < 0.02 else "ok",
                  **({"started": True} if pick.random() < 0.01 else {}))
        store(m + 0.51, "sensor.health", sensor="door", state="ok")
        for sensor, node in (("b-cam", "pi"), ("zz-cam", "zz-po"), ("a-cam", "zz-po"), ("door", "zz-po"),
                             *([("zz-old", "zz-po"), ("a-cam", "zz-gone")] if m > 1900 else [])) if others else ():
            if extra.random() < 0.9:
                store(m + 0.52, "sensor.health", sensor=sensor, node=node, state=extra.choice(["ok", "failed"]),
                      simulated=sensor == "zz-cam" and extra.random() < 0.1)
    for n in range(80):
        m = pick.randrange(2, 2 * 1440) + n / 1000
        what, late = pick.choice(["enter", "enter", "line", "door"]), pick.choice([0, 0, 0, 7, 90])
        name = {"enter": "Gate", "line": "Kerb"}.get(what)
        if name and not there(name, m):
            continue
        if name and turned[name]:  # it sees what can be seen there at that time
            what = "enter" if kind(name, m) == "zone" else "line"
        if what == "enter":
            store(m, "vision.vehicle.entered", late, zone=name, track_id=f"g{n}", simulated=pick.random() < 0.2)
            if pick.random() < 0.6 and m > 9:
                store(m - 8, "vision.vehicle.exited", late, zone=name, track_id=f"g{n}", dwell_s=480)
        elif what == "line":
            store(m, "vision.vehicle.crossed_in", late, zone=name)
        else:
            store(m, "contact.state", late, sensor="door", zone="Porch", name="door", open=pick.random() < 0.5)
    for n in range(120 if others else 0):
        m, late = extra.randrange(2, 2 * 1440) + 0.6 + n / 1000, extra.choice([0, 0, 30, 200])
        zone, sensor, node = extra.choice([
            ("zz-Yard", "a-cam", "pi"), ("zz-Attic", "a-cam", "pi"), (None, "a-cam", "pi"), ("Gate", "b-cam", "pi"),
            ("Gate", "zz-cam", "zz-po"), ("zz-Till", "zz-cam", "zz-po"), ("Gate", "a-cam", "zz-po")])
        store(m, extra.choice(["vision.vehicle.entered", "vision.person.entered"]), late, track_id=f"zz{n}", zone=zone,
              sensor=sensor, node=node)
        if n % 5 == 0:
            store(m + 0.01, "vision.motion.detected", sensor="a-cam", area_fraction=0.1)
            store(m + 0.02, "vision.vehicle.crossed_in", zone="zz-Line")
            store(m + 0.03, "weather.observation", sensor="zz-wx", node="zz-po", temp_c=5.0, raining=True)
            store(m + 0.03, "rf.band_power", sensor="zz-sdr", node="zz-po", band="ism", power_dbm=-50,
                  noise_floor_dbm=-90, occupancy=0.1)
            store(m + 0.04, "gps.fix", sensor="zz-gps", node="zz-po", fix="none")
            store(m + 0.05, "contact.state", sensor="zz-lock", zone="zz-Safe", name="lock", open=True)
            store(m + 0.05, "contact.state", sensor="door", node="zz-po", zone=extra.choice(["Porch", "zz-Porch"]),
                  name="door", open=True)
            store(m + 0.05, "contact.state", node="zz-po", zone="Gate", name="gate", open=True)
            store(m + 0.06, "contact.state", sensor="door", name="door", open=True)
            store(m + 0.07, "presence.enrolled_device", sensor="zz-ble", enrollment_ref="tablet", present=True)

    def deletes(random_, prefix):
        first, long = random_.randrange(100, 2 * 1440), random_.randrange(5, 60)
        does(random_.randrange(0, 90), lambda: s.core.delete_events(
            s.now, "admin", since=format_ts(s.ago(minutes=first)), prefix=prefix,
            until=format_ts(s.ago(minutes=first - long))))
    # what may take something of theirs is the same in both
    deletes(pick, pick.choice(["vision.", "vision.vehicle.", ""] if GATE in given else ["contact.", "sensor.", ""]))
    deletes(pick, "sensor.view")
    does(50, lambda: s.core.set_retention({"standard": 60, "short": 1 if seed % 8 == 6 else 5}, s.now, "admin"))
    if seed % 8 == 6:
        does(49, lambda: s.core.apply_retention(s.now))
    if seed % 4 == 3:
        does(40, lambda: s.core.audit(s.now, "restore.carried", {"events": 3, "refused": 0, "since": format_ts(
            s.ago(minutes=700)), "until": format_ts(s.ago(minutes=600))}))
    if others:
        # what never said what it is may have sent anything, so with it such a deletion may take something of theirs
        own = [] if seed % 8 > 3 else ["contact."] if DOOR not in given else ["vision."] if GATE not in given else []
        for prefix in (*FOREIGN, *own):
            deletes(extra, prefix)
        for where in ({"sensor": "b-cam"}, {"zone": "zz-Yard"}, {"sensor": "zz-cam", "zone": "Gate"}):
            where["since"] = format_ts(s.ago(days=1))
            does(30, lambda where=where: forget(s.core, s.now, "admin", **where,
                                                expect=forget_count(s.core, **where)["count"]))
        does(1200, lambda: s.core.audit(s.ago(minutes=1200), "consent.granted", {
            "node": "zz-po", "sensor": "a-cam", "ends": format_ts(s.ago(minutes=1000))}))
        does(1000, lambda: s.core.audit(s.ago(minutes=1000), "consent.expired", {"node": "zz-po", "sensor": "a-cam"}))
        does(900, lambda: s.core.audit(s.ago(minutes=900), "reject.unregistered_metadata", {
            "node": "pi", "sensor": "b-cam", "event_type": "vision.vehicle.entered",
            "day": format_ts(s.ago(minutes=900))[:10]}))
        does(20, lambda: cameras.remove(s.core, "zz-po", "zz-old", None, s.now, "admin"))
        does(20, lambda: Attention(s.core).forget("zz-gone", s.now, "admin"))
    for _, do in sorted(rows, key=lambda r: -r[0]):
        do()
    cameras.update(s.core, s.now + timedelta(seconds=90))
    save_rules(s, *RULES)


def plain(value):
    """Without what is drawn by chance on each install. Of the ids that a banner knows its matches by, their number
    stays; that they are of events which the account may see is looked at apart."""
    if isinstance(value, dict):
        return {k: len(v) if k == "keys" else plain(v) for k, v in value.items() if k not in ("event_id", "next")}
    return [plain(v) for v in value] if isinstance(value, list) else value


def cursor(page):
    """The place in a list. It has the number of a row, which counts what others sent: only this server can read it."""
    return urlsafe_b64decode(page["next"] + "=")


@pytest.mark.parametrize("seed", range(8))
def test_no_answer_changes_with_what_was_not_given(tmp_path, monkeypatch, seed):
    """Two installs that differ only in that, and every route that a limited account has for data. A token that is
    limited to the same places is asked what it can read of them, and is told what the account is told."""
    now = datetime.now(UTC).replace(microsecond=0)
    stop_clock(monkeypatch, now + timedelta(seconds=10))
    monkeypatch.setattr(tokens, "PER_MINUTE", 10_000)
    given = GIVEN[seed % 4]

    def answers(others):
        (tmp_path / str(others)).mkdir()
        s = Site(tmp_path / str(others), now)
        try:
            fill(s, seed, others, given)
            limit(s, *given)
            AuthStore(s.auth).set_user("zoe", PW, "viewer", limited=True)
            limit(s, *([("pi", "a-cam", "zz-Yard"), DOOR] if others else [GATE, LINE]), name="zoe")
            AuthStore(s.auth).set_user("yan", PW, "viewer", limited=True)
            limit(s, *PART[seed % 4] | ({EYE} if seed % 8 > 3 else set()), name="yan")
            out, texts = {}, []
            # one after the other, so that an answer that is kept for the next one would show
            clients = [(role, s.client(role)) for role in ("zoe", "yan", "viewer", "operator")]
            clients.append(("token", token_client(s, *given - {GONE})))  # a place that is not shown cannot be given
            if GONE in given:  # as a place that was shown when the token was made, and is not any more
                with sqlite3.connect(s.auth) as db:
                    db.execute("DELETE FROM token_places")
                    db.execute("DELETE FROM tokens")
                clients[-1] = ("token", token_client(s, *given))
            for path in ASKED:
                for url, filters in ASKED[path]:
                    for role, c in clients:
                        if role == "token" and path not in TOKEN_READS:
                            continue
                        r = c.get(address(s, url, filters))
                        assert r.status_code == 200, (url, r.text)
                        out[role, url, json.dumps(filters)] = said(r)
                        if filters == {} and url == "/api/history":
                            one, two = cursor(r.json()), cursor(c.get(address(s, url, filters)).json())
                            assert len(one) == len(two) == 16 + 51 + 32 and len(r.json()["next"]) == 132
                            assert sum(a == b for a, b in zip(one, two, strict=True)) < 20, "not in the clear"
                        if role in ("viewer", "yan", "token"):
                            texts.append((url, filters, str(said(r))))
            for role, c in clients[1:3]:  # yan and viewer: a banner names only events that they can list
                listed = {e["event_id"] for e in c.get(f"/api/history?{query(s)}").json()["events"]}
                keys = {k for a in c.get("/api/alerts").json()["alerts"] for k in a["keys"]}
                assert keys <= listed, role
            return out, texts
        finally:
            s.core.close()
    (with_, texts), (without, _) = answers(True), answers(False)
    assert [k for k in with_ if k[0] in ("viewer", "yan", "token") and with_[k] != without[k]] == []
    asked = [k for k in with_ if k[0] == "token"]
    assert {url.split("?")[0] for _, url, _ in asked} == set(ASKED) & TOKEN_READS
    assert [k for k in asked if with_[k][1] != with_["viewer", k[1], k[2]][1]] == []
    assert [(url, filters) for url, filters, text in texts if "zz" in text] == []
    # and it is not empty, nor would another account have been told the same
    page = with_["viewer", "/api/history", "{}"][1]
    assert {(e["node_id"], e["sensor_id"], e["zone"]) for e in page["events"]} == given - {GONE}
    assert page["total"] == len(page["events"])
    assert page["coverage"]["gaps"] or given == {DOOR}, "the outage of its camera is told"
    assert with_["operator", "/api/history", "{}"] != without["operator", "/api/history", "{}"]
    me = with_["viewer", "/api/me", "null"][1]["places"]
    assert me["given"] == len(given) and len(me["shown"]) == len(given - {GONE})
    summary = with_["viewer", "/api/summary?days=2", "null"][1]
    counts = [n for n in summary["arrivals_by_day"].values() if n]
    assert bool(counts) == (GATE in given)
    assert (0 in summary["arrivals_by_day"].values()) <= (GONE not in given), "it is not known that it was none"
    alerts, past = (with_["viewer", url, "null"][1] for url in ("/api/alerts", "/api/alerts/history?days=7"))
    assert {r["type"].split(".")[0] for r in alerts["rules"]} == {"vision", "contact"}, "no system or presence rule"
    assert past["problems_since"] is None and past["entries"] and {z for e in past["entries"] for z in e["zones"]} <= {
        place for *_, place in given - {GONE}}
    for path in ("/api/summary?days=2", "/api/digest?hours=72", "/api/report", "/api/alerts", "/api/alerts/history"):
        differs = [k for k in with_ if k[0] == "operator" and k[1].startswith(path) and with_[k] != without[k]]
        assert differs, (path, "the hidden part is in what others are told")


def weeks_of(s, seed, others):
    """Five weeks with a visit or some at the gate each day, and beside them what makes other days unusual."""
    pick, extra = random.Random(seed), random.Random(1000 + seed)
    rows, days = [], 35
    s.core.set_retention({"standard": 90, "short": 60}, s.ago(days=70), "admin")
    for m in range(days * 1440, -1, -14):
        silent = 9000 < m < 9500 or 20000 < m < 20100
        cams = [] if silent else [("pi", "a-cam")]
        if others and not 5000 < m < 9000 and m > extra.randrange(3000):
            cams.append(("pi", "b-cam"))
        for node, sensor in cams:
            rows.append((m + 0.5, "sensor.health", {"node": node, "sensor": sensor, "state": "ok"}))
        if m % 56 == 0:
            for zone in ("Gate", *(["zz-Yard"] if others else [])):
                rows.append((m + 0.4, "sensor.zones", {"zone": zone, "polygon": SQUARE}))
            for _, sensor in {("pi", "a-cam"), *cams}:
                rows.append((m + 0.4, "sensor.adapter", {"sensor": sensor, "adapter": "yolo", "synthetic": False,
                                                         "vision_events": True, "vehicle_events": sensor == "a-cam"}))
        if others and m % 98 == 0:
            rows.append((m + 0.3, "weather.observation", {"sensor": "zz-wx", "temp_c": 5.0,
                                                          "raining": m % 3000 < 900}))
    for day in range(days):
        for n in range(30 if day == 1 else pick.randrange(1, 4)):
            m = day * 1440 + pick.randrange(1, 1430) + n / 100
            rows += [(m, "vision.vehicle.entered", {"zone": "Gate", "track_id": f"g{day * 100 + n}"}),
                     (m - 0.9, "vision.vehicle.exited", {"zone": "Gate", "track_id": f"g{day * 100 + n}",
                                                         "dwell_s": 54})]
        for n in range(extra.randrange(40) if others else 0):
            sensor, zone = extra.choice([("a-cam", "zz-Yard"), ("b-cam", "Gate"), ("a-cam", None)])
            rows.append((day * 1440 + extra.randrange(1, 1430) + n / 100, "vision.vehicle.entered",
                         {"zone": zone, "sensor": sensor, "track_id": f"zz{day * 100 + n}"}))
    for n, (m, kind, more) in enumerate(sorted(rows, key=lambda r: -r[0])):
        s.store(kind, m, **more)
        if n % 500 == 0:
            cameras.update(s.core, s.ago(minutes=m))
    cameras.update(s.core, s.now + timedelta(seconds=90))


def test_what_is_usual_goes_by_the_given_places_alone(tmp_path, monkeypatch):
    """Weeks of data, so that days, hours and weeks are compared with earlier ones. Also for a token without single
    events, which is told the figures."""
    now = datetime.now(UTC).replace(microsecond=0)
    stop_clock(monkeypatch, now + timedelta(seconds=10))
    asked = ["/api/summary?days=90", "/api/summary?days=35&source=real", "/api/summary?days=12", "/api/digest",
             "/api/digest?hours=72", "/api/progress?days=90", "/api/progress?days=12",
             f"/api/report?since={now - timedelta(days=36):%Y-%m-%d}&until={now:%Y-%m-%d}&by=week"]

    def answers(others):
        (tmp_path / str(others)).mkdir()
        s = Site(tmp_path / str(others), now)
        try:
            weeks_of(s, 1, others)
            limit(s, GATE)
            out = {(role, url): said(s.client(role).get(url)) for role in ("viewer", "operator") for url in asked}
            tool = token_client(s, GATE, events=False)
            for url in asked:  # in the site's time zone, which is the only one such a token gets
                if "tz=" not in url:
                    out["token", url] = said(tool.get(url))
            return out
        finally:
            s.core.close()
    with_, without = answers(True), answers(False)
    assert [k for k in with_ if k[0] in ("viewer", "token") and with_[k] != without[k]] == []
    assert any(role == "token" for role, _ in with_)
    assert [url for role, url in with_ if role == "operator" and with_[role, url] == without[role, url]] == []
    summary, progress = (without["viewer", f"/api/{name}?days=90"][1] for name in ("summary", "progress"))
    verdicts = {a["status"] for a in summary["anomalies"]}
    assert {"normal", "anomaly_high", "suppressed_incomplete_data"} <= verdicts, "days are compared"
    assert [f["status"] for f in progress["features"]] == ["ready", progress["features"][1]["status"]]
    assert progress["features"][1]["cells_ready"] > 100 and "weather" not in summary


def test_the_comparison_has_every_route_that_shows_data():
    """A route opened to limited accounts later is not compared until somebody adds it here."""
    assert {path for (_, path), kind in LIMITED.items() if kind == "filtered"} == set(ASKED)
    # what a limited token reads is what a token reads and a limited account has, and each of these is compared
    assert PLACE_READS == TOKEN_READS & {path for _, path in LIMITED}
    assert PLACE_READS - {"/api/range"} == TOKEN_READS & set(ASKED), "range says nothing of the data"


def test_no_answer_has_a_name_that_was_not_given(site, monkeypatch):
    """Of any GET route, open or refused."""
    monkeypatch.setattr(tokens, "PER_MINUTE", 10_000)
    fill(site, 1, True)
    limit(site, GATE)
    for c, refused in ((site.client("viewer"), {403}), (token_client(site, GATE), {401, 403})):
        for r in site.app.routes:
            if "GET" not in getattr(r, "methods", ()) or not r.path.startswith("/api/"):
                continue
            for url, filters in ASKED.get(r.path, [(URLS.get(r.path, r.path), None)]):
                if "Kerb" in str(filters) or "Porch" in str(filters):
                    continue
                got = c.get(address(site, url, filters))
                text = str(said(got))
                assert got.status_code in {200, *refused}, (url, text)
                for name in ("zz", "b-cam", "Kerb", "Porch", "door"):
                    assert name not in text, (url, name)


def alerts_of(c):
    """(the rules listed, by rule how many match now, by rule how many in the history, the word for the cameras)"""
    now, past = c.get("/api/alerts").json(), c.get("/api/alerts/history").json()
    named = {r["id"]: (r.get("type"), r.get("zone")) for r in now["rules"]}
    history = {}
    for e in past["entries"]:
        history[named[e["rule"]]] = history.get(named[e["rule"]], 0) + e["count"]
    return (set(named.values()), {named[a["rule"]]: a["count"] for a in now["alerts"]}, history, now.get("cameras_now"))


def test_the_alerts_of_a_limited_account(site):
    """Of its places alone: nothing that names no zone, no list of problems, nobody at home, and no rule that names a
    place by what only another one is."""
    for m in range(60, -1, -5):
        site.report(m + 0.2, "Gate")
        site.ok(m)
    site.report(3, "Yard", sensor="b-cam")
    site.store("sensor.lines", 3, sensor="b-cam", zone="Gate", points=DIAGONAL)  # there "Gate" is a line
    site.visit(20, "Gate", "t1")
    site.store(ENTERED, 18, track_id="t2")  # names no zone
    site.store(ENTERED, 17, zone="Yard", sensor="b-cam", track_id="t3")
    site.store(CROSSED_IN, 16, zone="Gate", sensor="b-cam")
    site.store("vision.motion.detected", 15, area_fraction=0.1)
    site.store(CONTACT, 14, sensor="door", name="door", open=True)  # names no zone
    site.store("presence.enrolled_device", 13, enrollment_ref="tablet", present=True)
    save_rules(site, *(r for r in RULES if r["id"] != f"{20:016x}"))  # it has the type and zone of another
    limit(site, GATE)
    listed, now, past, word = alerts_of(site.client("viewer"))
    assert listed == {(ENTERED, None), (ENTERED, "Gate"), (CROSSED_IN, None), (CONTACT, None),
                      ("vision.motion.detected", None), ("vision.vehicle.exited", "Gate")}
    assert now == past == {(ENTERED, None): 1, (ENTERED, "Gate"): 1}
    listed, now, _, _ = alerts_of(site.client("operator"))
    assert (None, None) in listed and now[ENTERED, None] == 3 and now[CROSSED_IN, "Gate"] == 1
    c = site.client("viewer")
    assert c.get("/api/alerts/choices").status_code == 403
    assert c.put("/api/alerts/quiet", json={"quiet": None}, headers=H).status_code == 403


@pytest.mark.parametrize("given, word", [
    ((GATE,), "watched"), ((GATE, GONE), "unknown"), ((DOOR,), "unknown"), ((LINE,), "unknown"), ((), "unknown")],
    ids=["a camera", "one that cannot be shown", "only a door", "only a line", "nothing"])
def test_nobody_is_said_to_watch_a_place_that_cannot_be_shown(site, given, word):
    watched_by(site)
    site.ok(1, sensor="door")
    site.store("sensor.zones", 1, sensor="door", zone="Porch", polygon=SQUARE)
    cameras.update(site.core, site.now + timedelta(seconds=90))
    save_rules(site, alert_rule(1, ENTERED))
    limit(site, *given)
    c = site.client("viewer")
    assert c.get("/api/alerts").json()["cameras_now"] == word
    assert (c.get("/api/alerts/history?days=1").json()["coverage"]["now"] == "watched") == (word == "watched")


@pytest.mark.parametrize("how", ["no zone", "a line"])
def test_a_viewer_is_not_told_that_a_detector_is_missing_whose_vehicles_they_count(site, how):
    """One camera has a zone and sees motion only; the vehicles come from one that shows the viewer no zone."""
    for m in range(400, -1, -5):
        for sensor, can in (("a-cam", False), ("b-cam", True)):
            site.store("sensor.adapter", m + 0.2, sensor=sensor, adapter="motion", synthetic=False, vision_events=True,
                       vehicle_events=can)
            if sensor == "a-cam":
                site.store("sensor.zones", m + 0.2, sensor=sensor, zone="Gate", polygon=SQUARE)
            elif how == "a line":
                site.store("sensor.lines", m + 0.2, sensor=sensor, zone="Kerb", points=DIAGONAL)
            site.ok(m, sensor=sensor)
    if how == "a line":
        site.store(CROSSED_IN, 90, sensor="b-cam", zone="Kerb")
    else:
        site.store(ENTERED, 90, sensor="b-cam", track_id="t1")
    for role in ("viewer", "operator"):
        c = site.client(role)
        assert [c.get(f"/api/{name}").json()["needs_detector"] for name in ("summary", "digest", "progress")] == [
            False] * 3, role


@pytest.mark.parametrize("kind, given, listed", [
    (ENTERED, (GATE,), True), (ENTERED, (DOOR,), False), (ENTERED, (LINE,), False),
    (CROSSED_IN, (LINE,), True), (CROSSED_IN, (GATE,), False), (CROSSED_IN, (DOOR,), False),
    (CONTACT, (DOOR,), True), (CONTACT, (GATE,), False), (CONTACT, (LINE,), False)])
def test_a_rule_is_of_a_place_only_as_what_that_place_is(site, kind, given, listed):
    """A rule for a camera's zone is not one for a door of that name, nor the other way round."""
    watched_by(site, lines=("Kerb",))
    site.store(CONTACT, 2, sensor="door", zone="Porch", name="door", open=True)
    site.ok(1, sensor="door")
    cameras.update(site.core, site.now + timedelta(seconds=90))
    limit(site, *given)
    name = {GATE: "Gate", LINE: "Kerb", DOOR: "Porch"}[given[0]]
    save_rules(site, alert_rule(1, kind, name))
    c = site.client("viewer")
    assert [len(c.get(f"/api/alerts{path}").json()["rules"]) for path in ("", "/history")] == [int(listed)] * 2


def test_the_places_are_not_looked_up_for_alerts_without_a_rule_for_them(site, monkeypatch):
    watched_by(site)
    limit(site, GATE)
    c, asked = site.client("viewer"), []
    shown = AlertRules.zones_shown
    monkeypatch.setattr(AlertRules, "zones_shown", lambda self, now: asked.append(1) or shown(self, now))
    for rules in ([], [{"id": f"{1:016x}", **SYSTEM}, alert_rule(2, "presence.enrolled_device")]):
        save_rules(site, *rules)
        assert c.get("/api/alerts").json()["rules"] == [] and not asked
    save_rules(site, alert_rule(1, ENTERED))
    assert len(c.get("/api/alerts").json()["rules"]) == 1 and asked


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


THREE = {"viewer": {GATE, LINE}, "guest": {GATE, ("pi", "a-cam", "Yard")}, "helper": {DOOR}}  # guest shares the gate


@pytest.fixture
def three(site):
    """Three limited accounts, and in each place another number of events."""
    site.report(5, "Gate", "Yard")
    site.store("sensor.lines", 5, zone="Kerb", points=DIAGONAL)
    for n, (_, sensor, place) in enumerate((GATE, LINE, ("pi", "a-cam", "Yard"), DOOR)):
        for m in range(2 ** n):
            kind, more = {"Kerb": ("vision.vehicle.crossed_in", {}),
                          "Porch": ("contact.state", {"name": "door", "open": True})
                          }.get(place, ("vision.person.entered", {"track_id": "t"}))
            site.store(kind, 4 - m / 10, sensor=sensor, zone=place, **more)
    for name, given in THREE.items():
        if name != "viewer":
            AuthStore(site.auth).set_user(name, PW, "viewer", limited=True)
        limit(site, *given, name=name)
    return site


def test_each_account_has_its_own_places(three):
    from fastapi.testclient import TestClient
    store = AuthStore(three.auth)
    for name, total in (("viewer", 1 + 2), ("guest", 1 + 4), ("helper", 8)):
        c, given = TestClient(three.app, base_url="http://localhost"), THREE[name]
        assert c.post("/api/login", json={"username": name, "password": PW}, headers=H).status_code == 200
        assert store.places_of(name) == store.who(c.cookies["sw_session"])[2] == given
        mine = c.get("/api/me").json()["places"]
        assert mine["given"] == len(given)
        assert {(p["node_id"], p["sensor_id"], p["place"]) for p in mine["shown"]} == given
        page = c.get(f"/api/history?{query(three)}").json()
        assert page["total"] == total
        assert {(e["node_id"], e["sensor_id"], e["zone"]) for e in page["events"]} == given
        choices = c.get(f"/api/history/choices?{query(three)}").json()
        assert set(choices["zones"]) == {place for *_, place in given}
        assert set(choices["sensors"]) == {sensor for _, sensor, _ in given}
    listed = three.client("admin").get("/api/accounts").json()["accounts"]
    assert {a["name"]: a["places"] for a in listed if "places" in a} == {n: len(g) for n, g in THREE.items()}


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


@pytest.mark.parametrize("given, gone, kept", [
    ({GATE, LINE}, ("vision.", "vision.vehicle.", "sensor.health"), (*FOREIGN, "contact.", "contact.state")),
    ({DOOR}, ("contact.", "contact.state", "sensor.health", ""), (*FOREIGN, "vision.", "vision.vehicle."))],
    ids=["camera", "door"])
def test_a_deletion_is_told_only_if_it_can_have_taken_something_of_theirs(site, given, gone, kept):
    for m in range(300, -1, -5):
        site.report(m + 0.2, "Gate")
        site.store("sensor.lines", m + 0.2, zone="Kerb", points=DIAGONAL)
        for sensor in ("a-cam", "door"):
            site.ok(m, sensor=sensor)
    site.store("contact.state", 290, sensor="door", zone="Porch", name="door", open=True)
    cameras.update(site.core, site.now + timedelta(seconds=90))
    limit(site, *given)
    c = site.client("viewer")
    span = {"since": format_ts(site.ago(minutes=280)), "until": format_ts(site.ago(minutes=9))}
    asked = [{}, *({"type": t} for t in ("weather.observation", "audit.privacy_drop", "sensor.health", "contact.state",
                                        "vision.vehicle.entered")), {"sensor": "door"}, {"zone": "Gate"}]

    def told():
        return [c.get(f"/api/history?{query(site, **span, **kw)}").json()["coverage"] for kw in asked]
    before = told()
    assert before[0]["state"] == "watched"
    assert [bool(cov["sensors"]) for cov in before[1:4]] == [False] * 3, "nothing that this account can be shown"
    for sensor in ("a-cam", "door"):
        site.core.audit(site.now, "reject.invalid_label", {
            "node": "pi", "sensor": sensor, "event_type": "gps.fix", "day": before[0]["since"][:10]})
    assert told() == before
    for prefix in kept:
        site.core.delete_events(site.now, "admin", prefix=prefix, since=format_ts(site.ago(minutes=200)),
                                until=format_ts(site.ago(minutes=180)))
        assert told() == before, prefix
    for n, prefix in enumerate(gone):
        site.core.delete_events(site.now, "admin", prefix=prefix, since=format_ts(site.ago(minutes=170 - 30 * n)),
                                until=format_ts(site.ago(minutes=160 - 30 * n)))
        gaps = told()[0]["gaps"]
        assert len(gaps) == n + 1 and gaps[0]["reason"] == "other", (prefix, gaps)


def in_its_zone(s, sensor="a-cam", place="Gate", describes=True, node="pi"):
    """A camera that also says whether the gate is open, and saw somebody last."""
    for m in range(300, -1, -5):
        if describes:
            s.report(m + 0.2, "Gate", "Yard", sensor=sensor)
        else:
            for zone in ("Gate", "Yard"):
                s.store("sensor.zones", m + 0.2, sensor=sensor, zone=zone, polygon=SQUARE)
        s.ok(m, sensor=sensor)
    for m in (290, 150):
        s.store("contact.state", m, sensor=sensor, zone=place, name="gate", open=True, node=node)
        s.store("vision.vehicle.entered", m - 1, sensor=sensor, zone=place, track_id=f"t{m}")


@pytest.mark.parametrize("fills, sensor, gone, told", [
    (in_its_zone, "a-cam", ("contact.", 200, 100), True),
    (lambda s: in_its_zone(s, place="Yard"), "a-cam", ("contact.", 200, 100), False),
    (lambda s: in_its_zone(s, node="zz-po"), "a-cam", ("contact.", 200, 100), False),
    # nothing is left of what was deleted, but it has a zone, so it is a camera
    (lambda s: in_its_zone(s, "eye", describes=False), "eye", ("vision.", 300, 0), True)],
    ids=["both", "both elsewhere", "a sensor of the same name", "nothing left"])
def test_what_else_it_sent_there_is_missed_too(site, fills, sensor, gone, told):
    """Not only what is like the newest thing it sent."""
    fills(site)
    cameras.update(site.core, site.now + timedelta(seconds=90))
    limit(site, ("pi", sensor, "Gate"))
    c = site.client("viewer")
    span = {"since": format_ts(site.ago(minutes=280)), "until": format_ts(site.ago(minutes=9))}
    prefix, first, last = gone

    def unknown(kind):
        return c.get(f"/api/history?{query(site, **span, type=kind)}" if kind else f"/api/history?{query(site, **span)}"
                     ).json()["coverage"]["unknown_s"]
    before = unknown(None)
    assert before == 0
    site.core.delete_events(site.now, "admin", prefix=prefix, since=format_ts(site.ago(minutes=first)),
                            until=format_ts(site.ago(minutes=last)))
    assert unknown(None) == (60 * (min(first, 280) - max(last, 9)) if told else 0)


def test_a_contact_of_which_nothing_is_left_is_not_certain(site):
    """Then its place is not shown any more, and the list does not look complete."""
    for m in range(300, -1, -5):
        site.ok(m, sensor="door")
    site.store("contact.state", 290, sensor="door", zone="Porch", name="door", open=True)
    limit(site, DOOR)
    c = site.client("viewer")
    site.core.delete_events(site.now, "admin", prefix="contact.", since=format_ts(site.ago(minutes=300)),
                            until=format_ts(site.ago(minutes=200)))
    span = {"since": format_ts(site.ago(minutes=100)), "until": format_ts(site.ago(minutes=9))}
    assert c.get(f"/api/history?{query(site, **span)}").json()["coverage"]["unknown_s"] == 91 * 60


@pytest.mark.parametrize("ago", [99, 45])
def test_another_camera_of_the_node_does_not_finish_its_description(tmp_path, monkeypatch, ago):
    """It described itself anew and fell silent. Whether that was read may not depend on what a hidden one sends: it is
    after an hour by core's own clock, for everybody."""
    now = datetime.now(UTC).replace(microsecond=0)
    stop_clock(monkeypatch, now + timedelta(seconds=10))

    def answer(other):
        (tmp_path / str(other)).mkdir()
        s = Site(tmp_path / str(other), now)
        try:
            for m in range(300, ago, -5):
                s.report(m + 0.2, "Gate")
                s.ok(m)
            s.store("sensor.adapter", ago, adapter="motion", synthetic=False, vision_events=True, vehicle_events=False)
            s.store("sensor.zones", ago, zone="Gate", polygon=SQUARE)
            for m in range(ago - 1, -1, -5):
                if other:
                    s.ok(m, sensor="b-cam")
                    s.report(m, "Gate", sensor="b-cam")
                    cameras.update(s.core, s.ago(minutes=m))
            cameras.update(s.core, s.now + timedelta(seconds=90))
            limit(s, GATE)
            [mine] = [e for e in cameras.load(s.core)["cameras"] if e["sensor"] == "a-cam"]
            assert mine["setup"]["adapter"] == ("motion" if ago > 60 else "yolo")
            return plain(s.client("viewer").get(f"/api/history?{query(s, type='vision.vehicle.entered')}").json())
        finally:
            s.core.close()
    assert answer(True) == answer(False)


@pytest.mark.parametrize("full", [False, True])
def test_a_sensor_that_never_described_itself_makes_the_list_uncertain(tmp_path, monkeypatch, full):
    """Beside a camera that is watched all the time, with room on the list of cameras or without."""
    now = datetime.now(UTC).replace(microsecond=0)
    stop_clock(monkeypatch, now + timedelta(seconds=10))
    monkeypatch.setattr(cameras, "MAX_CAMERAS", 1 if full else 500)

    def answers(hidden):
        (tmp_path / str(hidden)).mkdir()
        s = Site(tmp_path / str(hidden), now)
        try:
            for m in range(400, -1, -5):
                s.report(m + 0.2, "Gate")
                s.ok(m)
            never_described(s)
            if hidden:
                s.store("weather.observation", 0, sensor="eye", temp_c=5.0)
            cameras.update(s.core, s.now + timedelta(seconds=90))
            limit(s, GATE, ("pi", "eye", "Gate"))
            c = s.client("viewer")
            span = {"since": format_ts(s.ago(minutes=280)), "until": format_ts(s.ago(minutes=9))}
            return [c.get(f"/api/history?{query(s, **span, **kw)}").json()["coverage"] for kw in (
                {}, {"zone": "Gate"}, {"sensor": "eye"}, {"sensor": "a-cam"}, {"type": "contact.state"})]
        finally:
            s.core.close()
    got = answers(True)
    assert got == answers(False)
    assert [(len(a["sensors"]), a["unknown_s"]) for a in got[:4]] == [(2, 271 * 60)] * 2 + [(1, 271 * 60), (1, 0)]


@pytest.mark.parametrize("own, kind", [
    ([], "unknown"), (["contact.state"], "other"), (["vision.vehicle.entered"], "camera")])
def test_an_ordinary_viewer_does_not_learn_the_kind_from_a_hidden_zone(site, own, kind):
    """Of a sensor that never described itself: what it sent in a zone that viewers are not shown is left out."""
    said = {"contact.state": {"name": "door", "open": True}, "vision.vehicle.entered": {"track_id": "t1"}}
    site.ok(9, sensor="eye")
    for what, more in said.items():
        site.store(what, 5, sensor="eye", zone="zz-Yard", **more)
    for what in own:
        site.store(what, 4, sensor="eye", zone="Gate", **said[what])
    shown = frozenset({("pi", "eye", "Gate")})
    assert cameras.kind(site.core, "pi", "eye", False, *_in_zones(shown)) == kind
    assert cameras.kind(site.core, "pi", "eye", False) == "camera"


def described_late(s):
    """A camera that said what it is only 200 minutes ago."""
    for m in range(400, -1, -5):
        s.ok(m)
        s.store("sensor.zones", m + 0.2, zone="Gate", polygon=SQUARE)
        if m <= 200:
            s.report(m + 0.2, "Gate")


def never_described(s):
    """An old node, whose sensor could be anything."""
    for m in range(400, -1, -5):
        s.ok(m, sensor="eye")
        s.store("sensor.zones", m + 0.2, sensor="eye", zone="Gate", polygon=SQUARE)


def without_health(s):
    """It only draws a zone."""
    for m in range(400, -1, -5):
        s.store("sensor.zones", m + 0.2, sensor="eye", zone="Gate", polygon=SQUARE)


def a_door(s):
    for m in range(400, -1, -5):
        s.ok(m, sensor="door")
    s.store("contact.state", 390, sensor="door", zone="Porch", name="door", open=True)


def a_door_and_a_simulated_one(s):
    """The simulated one counts only while no real one is at a place of that name."""
    a_door(s)
    for m in range(400, -1, -5):
        s.ok(m, sensor="sim-door", simulated=True)
    s.store("contact.state", 390, sensor="sim-door", zone="Cellar", name="door", open=True, simulated=True)


@pytest.mark.parametrize("own, given, hidden", [
    (described_late, GATE, [("vision.vehicle.entered", {"zone": "zz-Yard", "track_id": "t1"})]),
    (never_described, ("pi", "eye", "Gate"), [("vision.vehicle.entered", {"zone": "zz-Yard", "track_id": "t1"})]),
    (never_described, ("pi", "eye", "Gate"), [("weather.observation", {"temp_c": 5.0})]),
    (never_described, ("pi", "eye", "Gate"), [("contact.state", {"zone": "zz-Shed", "name": "shed", "open": True})]),
    (without_health, ("pi", "eye", "Gate"), [("weather.observation", {"temp_c": 5.0})]),
    (a_door, DOOR, [("weather.observation", {"temp_c": 5.0})]),
    (a_door, DOOR, [("weather.observation", {"zone": "zz-Shed", "temp_c": 5.0})]),
    (a_door, DOOR, [("contact.state", {"zone": "zz-Shed", "name": "shed", "open": True})]),
    (a_door_and_a_simulated_one, DOOR, [("contact.state", {"zone": "Cellar", "name": "cellar", "open": True})])],
    ids=["described late", "never described", "nor what it measures", "nor its other contact", "without health",
         "a door that measures", "the same in a zone", "a second door", "in place of a simulated one"])
def test_what_a_sensor_sent_elsewhere_says_nothing_of_it(tmp_path, monkeypatch, own, given, hidden):
    now = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    stop_clock(monkeypatch, now + timedelta(seconds=10))

    def answers(others):
        (tmp_path / str(others)).mkdir()
        s = Site(tmp_path / str(others), now)
        try:
            for minutes in (390, 300) if others else ():
                for kind, more in hidden:
                    s.store(kind, minutes - 1, sensor=given[1], **more)
            own(s)
            for kind, more in hidden if others else ():
                s.store(kind, 0, sensor=given[1], **more)
            cameras.update(s.core, s.now + timedelta(seconds=90))
            limit(s, given, *([("pi", "sim-door", "Cellar")] if own is a_door_and_a_simulated_one else []))
            c = s.client("viewer")
            return [(kw, plain(c.get(f"/api/history?{query(s, **kw)}").json())) for kw in (
                {}, {"type": "vision.vehicle.entered"}, {"type": "contact.state"}, {"zone": "zz-Shed"},
                {"zone": "zz-Yard"}, {"zone": given[2]}, {"zone": "Cellar"})]
        finally:
            s.core.close()
    with_, without = answers(True), answers(False)
    assert [kw for (kw, a), (_, b) in zip(with_, without, strict=True) if a != b] == []
    assert bool(without[0][1]["coverage"]["sensors"]) == (own is not without_health)
    assert without[0][1]["coverage"]["state"] != "watched"


# -- the overview, the activity and the report ------------------------------------------------------------------
def watched_by(s, sensors=("a-cam",), *, zones=("Gate",), lines=(), since=400, until=0, every=5, **kw):
    for m in range(since, until - 1, -every):
        for sensor in sensors:
            s.report(m + 0.2, *zones, sensor=sensor, **kw)
            s.store("sensor.lines", m + 0.2, sensor=sensor, count=len(lines), **kw)
            for line in lines:
                s.store("sensor.lines", m + 0.2, sensor=sensor, zone=line, points=DIAGONAL, **kw)
            s.ok(m, sensor=sensor, **kw)
    cameras.update(s.core, s.now + timedelta(seconds=90))


def rows_of(csv_text):
    return list(csv.DictReader(io.StringIO(csv_text)))


def report_of(c, s, **kw):
    how = "&".join(f"{k}={v}" for k, v in kw.items())
    r = c.get(address(s, f"/api/report?since={{first}}&until={{last}}&{how}"))
    assert r.status_code == 200, r.text
    return rows_of(r.text)


def numbers(value):
    """Every number and None in an answer, by where it stands."""
    if isinstance(value, dict):
        return [(f"{k}.{at}" if at else k, n) for k, v in value.items() for at, n in numbers(v)]
    if isinstance(value, (list, tuple)):
        return [(at, n) for v in value for at, n in numbers(v)]
    return [("", value)] if value is None or type(value) in (int, float) else []


def test_no_figure_is_0_or_complete_while_a_given_place_cannot_be_shown(site):
    """The other places were watched all the time, and nothing was seen there."""
    watched_by(site, zones=("Gate",), lines=("Kerb",), since=3000)
    limit(site, GATE, LINE)
    c = site.client("viewer")
    before = c.get("/api/summary?days=1").json()
    assert before["vehicles_present"] == 0 and 0 in before["arrivals_by_day"].values()
    assert before["coverage"]["state"] == "watched" and before["coverage"]["some_s"] == 86400
    assert c.get("/api/first-run").json() == {"state": "real", "next_step": "none", "events_24h": {
        "real": 0, "simulated": 0}, "sensors": {"real": 1, "simulated": 0}}
    limit(site, GONE)
    c = site.client("viewer")
    s = c.get("/api/summary?days=2").json()
    told = {"arrivals_by_day", "departures_by_day", "arrivals_by_week", "departures_by_week", "heatmap",
            "vehicles_present", "visits", "anomalies"}
    counts = {at: {n for where, n in numbers(s[at])} for at in told}
    assert counts == dict.fromkeys(told, {None}), counts
    assert set(numbers(s["baseline_hour_of_week"]["all"])) == {("", None)}
    assert {a["status"] for a in s["anomalies"]} == {"suppressed_incomplete_data"}
    assert s["coverage"]["state"] == "unknown" and s["coverage"]["some_s"] == s["coverage"]["watched_s"] == 0
    assert {g["reason"] for g in s["coverage"]["gaps"] if not g["sensors"]} == {"place_not_shown"}
    # the line is still watched, and so is its count of none
    assert set(s["lines"]["Kerb"]["today"].values()) == {0}
    d = c.get("/api/digest").json()
    assert (d["arrivals"], d["visits"], {h["count"] for h in d["hours"]}) == (None, None, {None})
    assert d["lines"][0].startswith("Arrivals: not known") and d["lines"][0].endswith("a place cannot be shown.")
    assert "nothing here is complete" in d["lines"][1] and "Unusual hours: not known." in d["lines"]
    assert not any("No gap" in line for line in d["lines"])
    p = c.get("/api/progress").json()
    assert [f["status"] for f in p["features"]] == ["not_shown", "not_shown"]
    assert not any(f.get("first_result") or f.get("complete_on") for f in p["features"])
    assert c.get("/api/first-run").json() == {"state": "unknown", "next_step": "none", "events_24h": {
        "real": None, "simulated": None}, "sensors": {"real": 1, "simulated": None}}
    by_area = {row["area"]: row for row in report_of(c, site) if row["ended"] == "no"}
    assert by_area["site"]["vehicles"] == by_area["site"]["people"] == "" and by_area["zone"]["vehicles"] == "0"
    assert by_area["site"]["state"] == "unknown" and "place_not_shown" in by_area["site"]["reasons"]
    # what was seen is told all the same
    site.visit(20, "Gate", "t1")
    s = c.get("/api/summary?days=2").json()
    assert (s["visits"], s["zones"], [n for n in s["arrivals_by_day"].values() if n]) == (1, {"Gate": 1}, [1])
    assert c.get("/api/digest").json()["lines"][1].startswith("A place that this account was given")


def test_a_0_of_a_time_in_which_nobody_watched_is_not_known(site):
    """Also with every place shown, and only for that time."""
    watched_by(site, since=60)
    now = site.now
    limit(site, GATE)
    c = site.client("viewer")
    s = c.get("/api/summary?days=2").json()
    grid = [n for row in s["heatmap"] for n in row]
    hours = {(at.weekday(), at.hour) for at in (now - timedelta(minutes=m) for m in range(0, 60, 5))}
    assert {(i // 24, i % 24) for i, n in enumerate(grid) if n == 0} <= hours | {
        ((now - timedelta(minutes=61)).weekday(), (now - timedelta(minutes=61)).hour)} and 0 in grid and None in grid


def test_only_a_camera_with_a_zone_can_miss_a_visit(site):
    """One of which the account has only a line is not among those of the visits, and one with only a line of all
    the places gives no count of visits."""
    watched_by(site, zones=("Gate",))
    watched_by(site, ("b-cam",), zones=(), lines=("Path", "Quay"))
    site.store("sensor.health", 100, sensor="b-cam", state="failed")
    site.store("vision.vehicle.crossed_in", 30, sensor="b-cam", zone="Path")
    path = ("pi", "b-cam", "Path")
    limit(site, GATE, path, ("pi", "b-cam", "Quay"))
    c = site.client("viewer")
    s = c.get("/api/summary?days=1").json()
    assert [x["sensor_id"] for x in s["coverage"]["sensors"]] == ["a-cam"]
    assert {line: n["total"]["vehicles_in"] for line, n in s["lines"].items()} == {"Path": 1, "Quay": 0}
    assert {(r["area"], r["zone"]) for r in report_of(c, site)} == {
        ("site", ""), ("zone", "Gate"), ("line", "Path"), ("line", "Quay")}
    Limits(AuthStore(site.auth)).change("viewer", remove=[GATE])
    s = site.client("viewer").get("/api/summary?days=1").json()
    assert (s["coverage"]["sensors"], s["visits"], s["vehicles_present"]) == ([], None, None)
    assert s["lines"]["Path"]["total"]["vehicles_in"] == 1 and s["lines"]["Path"]["total"]["vehicles_out"] == 0


@pytest.mark.parametrize("report, present", [
    ({"state": "failed"}, None), ({"state": "ok", "started": True}, None),
    ({"state": "ok"}, 1), ({"state": "degraded"}, 1),
    ({"state": "failed", "sensor": "b-cam"}, 1), ({"state": "failed", "node": "zz-po"}, 1),
    ({"state": "ok", "started": True, "sensor": "b-cam"}, 1)],
    ids=["failed", "restarted", "ok", "a short fault", "another fails", "one of another node", "another restarts"])
def test_who_is_there_goes_by_the_health_of_its_own_camera(site, report, present):
    watched_by(site, until=5)
    site.store("vision.vehicle.entered", 4, zone="Gate", track_id="t1")
    site.store("sensor.health", 0.1, **report)  # after the last one
    limit(site, GATE)
    s = site.client("viewer").get("/api/summary?days=1").json()
    assert s["vehicles_present"] == present and s["coverage"]["some_s"] > 20000, "whatever was watched before"


def test_who_is_there_is_not_known_while_nobody_watches_now(site):
    """And 0 again once somebody does."""
    watched_by(site, since=1000, until=305)
    site.store("vision.vehicle.entered", 320, zone="Gate", track_id="t1")
    for m in range(300, 9, -5):
        site.report(m + 0.2, "Gate")
        site.store("sensor.health", m, state="failed")
    limit(site, GATE)
    c = site.client("viewer")
    s = c.get("/api/summary?days=1").json()
    assert (s["vehicles_present"], s["coverage"]["now"], s["arrivals_by_day"] != {}) == (None, "not_watched", True)
    assert sum(n or 0 for n in s["arrivals_by_day"].values()) == 1
    site.store("sensor.health", 5, state="ok", started=True)
    site.ok(0.5)
    assert c.get("/api/summary?days=1").json()["vehicles_present"] == 0


# -- a name that is a zone at one time and a line at another ----------------------------------------------------
KERB = ("pi", "b-cam", "Kerb")


def turning(s, first, second, at=700, silent=(1300, 900), since=2000, also=(), other=(0, 0)):
    """a-cam has the zone Gate all the time, and is silent in `other`.
    b-cam has Kerb, as a `first` until `at` minutes ago, then a `second`."""
    for m in range(since, -1, -5):
        if not other[0] > m > other[1]:
            s.ok(m)
            if m % 60 == 0:
                s.report(m + 0.2, "Gate")
        if silent[0] > m > silent[1]:
            continue
        s.ok(m, sensor="b-cam")
        if m % 60 == 0:
            what = first if m > at else second
            s.report(m + 0.2, *also, *(["Kerb"] if what == "zone" else []), sensor="b-cam")
            s.store("sensor.lines", m + 0.2, sensor="b-cam", count=int(what == "line"))
            if what == "line":
                s.store("sensor.lines", m + 0.2, sensor="b-cam", zone="Kerb", points=DIAGONAL)
        cameras.update(s.core, s.ago(minutes=m))
    cameras.update(s.core, s.now + timedelta(seconds=90))


def test_a_camera_whose_zone_became_a_line_is_missed_for_the_time_before(site):
    turning(site, "zone", "line")
    for n in range(3):
        site.visit(800 + n, "Kerb", f"t{n}", sensor="b-cam")
    limit(site, GATE, KERB)
    own, all_of = (site.client(role) for role in ("viewer", "operator"))
    s, whole = (c.get("/api/summary?days=1").json() for c in (own, all_of))
    assert sum(n or 0 for n in s["arrivals_by_day"].values()) == 3
    for key in ("state", "not_watched_s", "some_s"):
        assert s["coverage"][key] == whole["coverage"][key], key
    assert s["coverage"]["unknown_s"] == 3600, "between the two descriptions it may have been either"
    assert s["coverage"]["state"] == "partly" and s["coverage"]["not_watched_s"] > 23000
    assert [x["sensor_id"] for x in s["coverage"]["sensors"]] == ["a-cam", "b-cam"]
    assert s["incomplete_days"] == whole["incomplete_days"] != []
    d = own.get("/api/digest").json()
    assert any("pi/b-cam" in line for line in d["lines"]) and "No gap" not in str(d["lines"])
    assert 0 <= d["counts"]["incomplete"] - all_of.get("/api/digest").json()["counts"]["incomplete"] <= 2
    assert d["counts"]["incomplete"] > 5
    rows = report_of(own, site)
    kerb = [r for r in rows if r["zone"] == "Kerb" and r["area"] == "zone" and r["vehicles"]]
    assert sum(int(r["vehicles"]) for r in kerb) == 3
    assert "silent" in str([r["reasons"] for r in kerb]) and float(kerb[0]["watched_s"]) > 0
    assert "silent" in str([r["reasons"] for r in rows if r["area"] == "site"])
    assert {(r["area"], r["zone"]) for r in rows} == {
        ("site", ""), ("zone", "Gate"), ("zone", "Kerb"), ("line", "Kerb")}


@pytest.mark.parametrize("first, second", [("zone", "line"), ("line", "zone")])
def test_a_name_counts_only_as_what_it_was(site, first, second):
    """Nothing came. While it was a line, the zone of its name has no 0, and the other way round."""
    turning(site, first, second, silent=(0, 0), since=4 * 1440, at=2 * 1440, also=("Shed",))
    limit(site, GATE, KERB, ("pi", "b-cam", "Shed"))
    c = site.client("viewer")
    zone = {r["period"]: r["vehicles"] for r in report_of(c, site) if (r["area"], r["zone"]) == ("zone", "Kerb")}
    line = {r["period"]: r["vehicles_in"] for r in report_of(c, site) if (r["area"], r["zone"]) == ("line", "Kerb")}
    before, after = (f"{site.ago(minutes=m):%Y-%m-%d}" for m in (3 * 1440 + 1, 1440))
    if first == "line":
        zone, line = line, zone
    assert (zone[before], zone[after], line[before], line[after]) == ("0", "", "", "0")
    assert c.get("/api/summary?days=1").json()["coverage"]["state"] == "watched"


def test_between_two_descriptions_it_is_not_known_what_a_name_was(site):
    """It was a zone 720 minutes ago and a line 660 minutes ago."""
    turning(site, "zone", "line", silent=(0, 0))
    limit(site, GATE, KERB)
    c = site.client("viewer")

    def state(first, last, kind="vision.vehicle.entered"):
        when = {"since": format_ts(site.ago(minutes=first)), "until": format_ts(site.ago(minutes=last))}
        return c.get(f"/api/history?{query(site, type=kind, zone='Kerb', **when)}").json()["coverage"]["state"]
    assert [state(*when) for when in ((790, 730), (700, 670), (650, 600))] == ["watched", "unknown", "unknown"]
    assert [state(*when, "vision.vehicle.crossed_in") for when in ((790, 730), (650, 600))] == ["unknown", "watched"]


def test_a_name_counts_as_a_zone_while_another_camera_has_one(site):
    """The one of which it is a line by now is not missed there any more."""
    turning(site, "zone", "line", silent=(0, 0), since=3000, at=2200)
    for m in range(3000, -1, -60):
        site.report(m + 0.1, "Gate", "Kerb")
    limit(site, GATE, KERB, LINE)
    day = f"{site.ago(minutes=1440):%Y-%m-%d}"
    [row] = [r for r in report_of(site.client("viewer"), site)
             if (r["area"], r["zone"], r["period"]) == ("zone", "Kerb", day)]
    assert (row["state"], row["vehicles"], row["reasons"]) == ("watched", "0", "")


def test_what_came_before_the_records_is_not_known(site):
    """The camera was heard for hours before it first said what it has. What it named first says nothing of that."""
    for m in range(1400, -1, -5):
        site.ok(m)
        if m % 60 == 0 and m < 800:
            site.report(m + 0.2, "zz-Yard" if m > 500 else "Gate")
            site.store("sensor.lines", m + 0.2, count=int(m <= 500))
            if m <= 500:
                site.store("sensor.lines", m + 0.2, zone="Kerb", points=DIAGONAL)
        cameras.update(site.core, site.ago(minutes=m))
    cameras.update(site.core, site.now + timedelta(seconds=90))
    never = _Reader(site.core, site.ago(days=2), site.now, site.now, Scope(COUNTED, viewer_zones=Places((LINE,))), {}
                    )._never(LINE, "zone")
    [(first, last)] = never.spans
    assert site.ago(minutes=790) < first < site.ago(minutes=770) and last.year == 9999


@pytest.mark.parametrize("seed", range(12))
def test_the_total_is_what_follows_from_the_zones_alone(site, seed):
    """At any time: not watched if one of them was not, watched if all that were zones then were, and else not known.
    It never has a 0 that none of them has."""
    pick = random.Random(seed)
    names = {("pi", cam, f"{cam}-{n}") for cam in ("a", "b", "c") for n in range(pick.choice([1, 1, 2]))}
    days = 4 * 1440
    turns = {place: sorted(pick.sample(range(days), pick.choice([0, 1, 1, 2, 3]))) for place in sorted(names)}
    line_first = {place: pick.random() < 0.5 for place in sorted(names)}
    away = {place: pick.randrange(days) for place in sorted(names)}  # not named for five hours
    silent = {cam: [(a, a - pick.choice([20, 200, 900, 2000])) for a in pick.sample(range(days), 2)] for cam in "abc"}
    for m in range(days, -1, -10):
        for cam in "abc":
            if any(a > m > b for a, b in silent[cam]):
                continue
            site.store("sensor.health", m, sensor=cam, state="failed" if pick.random() < 0.02 else "ok")
            if m % 60 == 0:
                is_line = {p[2]: line_first[p] ^ (sum(m < at for at in turns[p]) % 2 == 1) for p in sorted(names)
                           if p[1] == cam and not away[p] >= m > away[p] - 300}
                site.report(m + 0.2, *(z for z, line in is_line.items() if not line), sensor=cam)
                site.store("sensor.lines", m + 0.2, sensor=cam, count=sum(is_line.values()))
                for z in (z for z, line in is_line.items() if line):
                    site.store("sensor.lines", m + 0.2, sensor=cam, zone=z, points=DIAGONAL)
        if m % 60 == 0:
            cameras.update(site.core, site.ago(minutes=m))
    cameras.update(site.core, site.now + timedelta(seconds=90))
    given = Places(tuple(sorted(names)))
    since = site.ago(minutes=pick.choice([days - 100, days // 2, 700]))
    scope = Scope(COUNTED, viewer_zones=given)
    whole = coverage(site.core, since, site.now, site.now, scope)
    reader = _Reader(site.core, since, site.now, site.now, scope, {})
    never = {p: reader._never(p, "zone") for p in given}
    rows = {p: whole.of_zone(p[2]) for p in given}
    edges = sorted({since, site.now, *(at for of in (whole.site, *rows.values()) for s in of for at in s[:2]),
                    *(at for spans in never.values() for s in spans.spans for at in s if since < at < site.now)})

    def at_(stretches, at):
        [s] = [s for s in stretches if s.start <= at < s.end]
        return s
    kinds = set()
    for a, b in zip(edges, edges[1:], strict=False):
        at = a + (b - a) / 2
        zones = [at_(rows[p], at) for p in given if not never[p].hits(at, at + timedelta(microseconds=1))]
        states = {s.state for s in zones}
        expected = ("not_watched" if "not_watched" in states else "watched" if states == {"watched"} else "unknown")
        total = at_(whole.site, at)
        assert (total.state, total.some) == (expected, any(s.some for s in zones)), (at, zones, total)
        kinds.add(expected)
        # and a zone has no 0 while it was a line
        assert not any(at_(rows[p], at).some for p in given if never[p].hits(at, at + timedelta(microseconds=1)))
    assert len(kinds) > 1 or seed


@pytest.mark.parametrize("hidden", ["weather.observation", "vision.motion.detected"])
def test_what_else_a_sensor_sent_that_never_said_what_it_is_changes_nothing(tmp_path, monkeypatch, hidden):
    """Whether it is on the list of the cameras goes by that."""
    now = datetime.now(UTC).replace(microsecond=0)
    stop_clock(monkeypatch, now + timedelta(seconds=10))

    def answers(others):
        (tmp_path / str(others)).mkdir()
        s = Site(tmp_path / str(others), now)
        try:
            for m in range(6000, -1, -10):
                s.ok(m)
                if m % 60 == 0:
                    s.report(m + 0.2, "Gate")
                if m <= 300:
                    s.ok(m, sensor="eye")
                    if m % 60 == 0:
                        s.store("sensor.zones", m + 0.2, sensor="eye", zone="Kerb" if m > 180 else "Other",
                                polygon=SQUARE)
                if others and m in (290, 10):
                    s.store(hidden, m - 0.5, sensor="eye", **(
                        {"temp_c": 5.0} if hidden.startswith("weather") else {"area_fraction": 0.1}))
                if m % 60 == 0:
                    cameras.update(s.core, s.ago(minutes=m))
            cameras.update(s.core, s.now + timedelta(seconds=90))
            save_rules(s, *RULES)
            limit(s, GATE, EYE)
            c = s.client("viewer")
            urls = [address(s, url, f) for asked in ASKED.values() for url, f in asked]
            urls += ["/api/history?" + query(s, **{"since": format_ts(s.ago(minutes=a)),
                                                   "until": format_ts(s.ago(minutes=b)), **f})
                     for a, b in ((3000, 2000), (5000, 400), (400, 0)) for f in (
                         {}, {"type": "vision.vehicle.entered"}, {"type": "vision.vehicle.entered", "zone": "Kerb"},
                         {"type": "vision.vehicle.crossed_in"}, {"sensor": "eye"})]
            return {url: said(c.get(url)) for url in urls}
        finally:
            s.core.close()
    with_, without = answers(True), answers(False)
    assert [url for url in with_ if with_[url] != without[url]] == []


def test_a_silence_that_ends_with_a_zone_may_have_missed_a_visit(site):
    """b-cam had a line, was silent for a day and a half, and came back with a zone, which is a line again by now."""
    for m in range(3000, -1, -5):
        site.ok(m)
        if m % 60 == 0:
            site.report(m + 0.2, "Gate")
        if 2300 > m > 205:
            continue
        site.ok(m, sensor="b-cam")
        if m % 60 == 0 or m == 205:
            zone = 210 > m > 100
            site.report(m + 0.2, *(["Kerb"] if zone else []), sensor="b-cam")
            site.store("sensor.lines", m + 0.2, sensor="b-cam", count=int(not zone))
            if not zone:
                site.store("sensor.lines", m + 0.2, sensor="b-cam", zone="Kerb", points=DIAGONAL)
        cameras.update(site.core, site.ago(minutes=m))
    cameras.update(site.core, site.now + timedelta(seconds=90))
    limit(site, GATE, KERB)
    for role in ("viewer", "operator"):
        when = query(site, since=format_ts(site.ago(minutes=2280)), until=format_ts(site.ago(minutes=300)))
        cover = site.client(role).get(f"/api/history?type=vision.vehicle.entered&{when}").json()["coverage"]
        assert (cover["state"], cover["watched_s"]) in (("not_watched", 0), ("unknown", 0)), role


def by_day(c, s, area, zone=""):
    got = c.get(f"/api/report?since={s.ago(days=6):%Y-%m-%d}&until={s.now:%Y-%m-%d}")
    return {r["period"]: r for r in rows_of(got.text) if (r["area"], r["zone"]) == (area, zone)}


def test_the_total_has_no_0_while_nothing_given_was_a_zone(site):
    """Only Kerb, a zone until three days ago."""
    turning(site, "zone", "line", at=3 * 1440, silent=(0, 0), since=7 * 1440)
    limit(site, KERB)
    c = site.client("viewer")
    total, own, passed = by_day(c, site, "site"), by_day(c, site, "zone", "Kerb"), by_day(c, site, "line", "Kerb")
    before, *after = (f"{site.ago(days=n):%Y-%m-%d}" for n in (5, 2, 1))  # whatever time of day it is
    assert (total[before]["vehicles"], total[before]["state"]) == ("0", "watched")
    for day in after:
        assert (total[day]["vehicles"], total[day]["state"], total[day]["some_s"]) == ("", "unknown", "0"), day
        assert own[day]["vehicles"] == "" and passed[day]["vehicles_in"] == "0"
    s = c.get("/api/summary?days=90").json()
    assert (s["vehicles_present"], s["visits"]) == (None, 0)
    assert [s["arrivals_by_day"][day] for day in (before, *after)] == [0, None, None]
    d = c.get("/api/digest").json()
    assert (d["arrivals"], d["visits"], {h["count"] for h in d["hours"]}) == (None, None, {None})
    assert d["lines"][0].startswith("Arrivals: not counted") and "Unusual hours: not known." in d["lines"]
    assert "No gap" not in str(d["lines"])
    p = c.get("/api/progress").json()
    assert [f["status"] for f in p["features"]] == ["no_zone"] * 2 and sum(p["complete_days_by_weekday"]) <= 4
    assert not any(f.get("first_result") or f.get("complete_on") for f in p["features"])


def test_the_total_has_no_0_while_the_only_zone_was_not_watched(site):
    turning(site, "zone", "line", at=4 * 1440, silent=(0, 0), since=5 * 1440, other=(3 * 1440, 1440))
    limit(site, GATE, KERB)
    c = site.client("viewer")
    total, gate = by_day(c, site, "site"), by_day(c, site, "zone", "Gate")
    day = f"{site.ago(days=2):%Y-%m-%d}"
    for row in (total[day], gate[day]):
        assert (row["vehicles"], row["state"], row["some_s"]) == ("", "not_watched", "0")


def test_the_digest_judges_the_hours_that_its_coverage_calls_watched(site):
    turning(site, "zone", "line", at=3 * 1440, silent=(1200, 0), since=5 * 1440)
    limit(site, GATE, KERB)
    d = site.client("viewer").get("/api/digest").json()
    assert (d["coverage"]["state"], d["counts"]["incomplete"], d["gaps"]) == ("watched", 0, [])


def test_the_digest_misses_no_place_that_was_a_zone_only_before_its_hours(site):
    """Pool was a zone until two and a half days ago, then a line, and is gone now. A line has no visits
    that a digest could miss."""
    for m in range(5 * 1440, -1, -10):
        site.ok(m)
        if m % 60 == 0:
            zone, line = m > 3600, 60 < m <= 3600
            site.report(m + 0.2, "Gate", *(["Pool"] if zone else []))
            site.store("sensor.lines", m + 0.2, count=int(line))
            if line:
                site.store("sensor.lines", m + 0.2, zone="Pool", points=DIAGONAL)
            cameras.update(site.core, site.ago(minutes=m))
    cameras.update(site.core, site.now + timedelta(seconds=90))
    limit(site, GATE, GONE)
    c = site.client("viewer")
    assert len(c.get("/api/me").json()["places"]["shown"]) == 1
    for hours, missed in ((24, False), (48, False), (72, True)):
        d = c.get(f"/api/digest?hours={hours}").json()
        assert (any("cannot be shown now" in line for line in d["lines"]), d["arrivals"]) == (missed, 0), hours
        assert (d["coverage"]["state"] == "watched") is not missed
    assert {f["status"] for f in c.get("/api/progress").json()["features"]}.isdisjoint({"not_shown", "no_zone"})


@pytest.mark.parametrize("seen", [0, 1, 2])
def test_visits_before_and_after_a_line_say_nothing_of_the_time_between(site, seen):
    """Kerb was a zone, a line for two days, and is a zone. With visits in these two days it was no line then."""
    for m in range(5 * 1440, -1, -10):
        site.ok(m)
        line = 1440 < m <= 3 * 1440
        if m % 60 == 0:
            site.report(m + 0.2, "Gate", *([] if line else ["Kerb"]))
            site.store("sensor.lines", m + 0.2, count=int(line))
            if line:
                site.store("sensor.lines", m + 0.2, zone="Kerb", points=DIAGONAL)
            cameras.update(site.core, site.ago(minutes=m))
    for m in (4 * 1440, 600, *((2900, 2850) if seen == 2 else ())):
        site.visit(m, "Kerb", f"t{m}")
    if seen == 1:  # one that has not ended
        site.store("vision.vehicle.entered", 2900, zone="Kerb", track_id="t")
    cameras.update(site.core, site.now + timedelta(seconds=90))
    never = _Reader(site.core, site.ago(days=5), site.now, site.now,
                    Scope(COUNTED, viewer_zones=Places((GATE, LINE))), {})._never(LINE, "zone").spans
    around = [tuple(round((site.now - at).total_seconds() / 60) for at in span) for span in never]
    # up to an hour before the description that says that it is a zone again
    assert around == [[(4320, 1500)], [(4320, 2960), (2840, 1500)], [(4320, 2960), (2789, 1500)]][seen]


@pytest.mark.parametrize("inside", [False, True])
def test_visits_of_the_same_day_as_a_short_line_say_nothing_of_it(tmp_path, monkeypatch, inside):
    """All within one day of UTC: Kerb is a zone, a line for five hours, and a zone, with a visit before and after."""
    now = datetime.now(UTC).replace(hour=15, minute=20, second=0, microsecond=0) - timedelta(days=1)
    stop_clock(monkeypatch, now + timedelta(seconds=10))
    site = Site(tmp_path, now)
    try:
        for m in range(1500, -1, -10):
            site.ok(m)
            line = 300 < m <= 600
            if m % 60 == 0:
                site.report(m + 0.2, "Gate", *([] if line else ["Kerb"]))
                site.store("sensor.lines", m + 0.2, count=int(line))
                if line:
                    site.store("sensor.lines", m + 0.2, zone="Kerb", points=DIAGONAL)
                cameras.update(site.core, site.ago(minutes=m))
        for m in (700, 100, *([450] if inside else [])):
            site.visit(m, "Kerb", f"t{m}")
        cameras.update(site.core, site.now + timedelta(seconds=90))
        never = _Reader(site.core, site.ago(minutes=1440), site.now, site.now,
                        Scope(COUNTED, viewer_zones=Places((GATE, LINE))), {})._never(LINE, "zone").spans
        around = [tuple(round((site.now - at).total_seconds() / 60) for at in span) for span in never]
        assert around == ([(600, 510), (389, 360)] if inside else [(600, 360)])
        limit(site, GATE, LINE)
        d = site.client("viewer").get("/api/history?type=vision.vehicle.entered&" + query(
            site, since=format_ts(site.ago(minutes=1440)), until=format_ts(site.now))).json()["coverage"]
        assert inside or d["unknown_s"] <= 7200
    finally:
        site.core.close()


def test_a_sensor_that_never_said_what_it_is_has_a_name_that_turns(site):
    """Kerb is a zone, a line for three days, and a zone. Each figure is certain only while the name was that."""
    for m in range(9 * 1440, -1, -10):
        site.ok(m, sensor="eye")
        if m % 60 == 0:
            line = 3000 < m <= 7260
            site.store("sensor.lines" if line else "sensor.zones", m + 0.2, sensor="eye", zone="Kerb",
                       **({"points": DIAGONAL} if line else {"polygon": SQUARE}))
            cameras.update(site.core, site.ago(minutes=m))
    for m in (9 * 1440 - 1, 1):  # that it can tell a vehicle is known by these; the last one is of today
        site.visit(m, "Kerb", f"t{m}", sensor="eye")
    site.store("vision.vehicle.crossed_in", 5000, sensor="eye", zone="Kerb")
    cameras.update(site.core, site.now + timedelta(seconds=90))
    limit(site, EYE)
    c = site.client("viewer")
    zone, total = by_day(c, site, "zone", "Kerb"), by_day(c, site, "site")
    was_line, is_zone = (f"{site.ago(days=n):%Y-%m-%d}" for n in (4, 1))
    for rows in (zone, total):
        assert (rows[is_zone]["vehicles"], rows[is_zone]["state"]) == ("0", "watched")
        assert (rows[was_line]["vehicles"], rows[was_line]["some_s"], rows[was_line]["state"]) == ("", "0", "unknown")


@pytest.mark.parametrize("swept", [False, True])
def test_before_the_reports_that_are_kept_nothing_tells_what_a_name_was(site, swept):
    """The reports of an eye are kept for two days, and its visits for longer. It was a line until 4000 minutes ago."""
    site.core.set_retention({"short": 2}, site.ago(days=20), "admin")
    for m in range(6 * 1440, -1, -10):
        site.ok(m, sensor="eye")
        if m % 60 == 0:
            line = m > 4000
            site.store("sensor.lines" if line else "sensor.zones", m + 0.2, sensor="eye", zone="Kerb",
                       **({"points": DIAGONAL} if line else {"polygon": SQUARE}))
    if swept:
        site.core.apply_retention(site.now)
    cameras.update(site.core, site.now + timedelta(seconds=90))

    def reader(days):
        return _Reader(site.core, site.ago(days=days), site.now, site.now,
                       Scope(COUNTED, viewer_zones=Places((EYE,))), {})
    [(first, last)] = reader(6)._surely(EYE).spans
    # up to the next full hour
    assert timedelta(0) <= first - site.ago(days=2) <= timedelta(hours=1) and last.year == 9999
    r = reader(6)
    assert r._never(EYE, "line").spans == [(first, last)] and r._never(EYE, "zone").spans == []


def test_a_sensor_heard_only_since_then_was_always_what_it_says_first(site):
    for m in range(3000, -1, -10):
        site.ok(m, sensor="eye")
        if m % 60 == 0 and m <= 2000:
            site.store("sensor.lines" if m > 900 else "sensor.zones", m + 0.2, sensor="eye", zone="Kerb",
                       **({"points": DIAGONAL} if m > 900 else {"polygon": SQUARE}))
    r = _Reader(site.core, site.ago(days=6), site.now, site.now, Scope(COUNTED, viewer_zones=Places((EYE,))), {})
    assert [was for _, was in r._turns(EYE)] == ["line", "zone"] and r._turns(EYE)[0][0].year == 1


@pytest.mark.parametrize("kind", ["zone", "line"])
@pytest.mark.parametrize("edge", ["the start", "what is kept"])
def test_a_mask_over_the_first_reports_of_an_eye_does_not_show(tmp_path, monkeypatch, edge, kind):
    """What a sensor that never said what it is reported of a place goes back to a time that is the same for all."""
    now = datetime.now(UTC).replace(microsecond=0)
    stop_clock(monkeypatch, now + timedelta(seconds=10))

    def answers(masked):
        (tmp_path / str(masked)).mkdir()
        s = Site(tmp_path / str(masked), now)
        try:
            if edge == "what is kept":
                s.core.set_retention({"short": 2}, s.ago(days=20), "admin")
            for m in range(5000, -1, -10):
                s.ok(m)
                s.ok(m, sensor="eye")
                if m % 60 == 0:
                    s.report(m + 0.2, "Gate")
                    if not masked or not (3000 < m if edge == "the start" else 2400 < m < 3400):
                        s.store("sensor.zones" if kind == "zone" else "sensor.lines", m + 0.2, sensor="eye",
                                zone="Kerb", **({"polygon": SQUARE} if kind == "zone" else {"points": DIAGONAL}))
                    cameras.update(s.core, s.ago(minutes=m))
            for m in (4990, 100):
                s.visit(m, "Kerb", f"t{m}", sensor="eye") if kind == "zone" else s.store(
                    "vision.vehicle.crossed_in", m, sensor="eye", zone="Kerb")
            s.core.apply_retention(s.now)
            cameras.update(s.core, s.now + timedelta(seconds=90))
            save_rules(s, *RULES)
            limit(s, GATE, EYE)
            c = s.client("viewer")
            urls = [address(s, url, f) for asked in ASKED.values() for url, f in asked]
            urls += ["/api/history?" + query(s, **{"since": format_ts(s.ago(minutes=a)),
                                                   "until": format_ts(s.ago(minutes=b)), **f})
                     for a, b in ((4600, 3500), (4600, 0), (2800, 2500)) for f in (
                         {}, {"type": "vision.vehicle.entered"}, {"type": "vision.vehicle.entered", "zone": "Kerb"},
                         {"type": "vision.vehicle.crossed_in"}, {"sensor": "eye"})]
            return {url: said(c.get(url)) for url in urls}
        finally:
            s.core.close()
    with_, without = answers(True), answers(False)
    assert [url for url in with_ if with_[url] != without[url]] == []


def test_a_line_tells_nothing_of_the_detector_that_a_zone_needs(site):
    """Gate is on a camera that sees motion only."""
    for m in range(400, -1, -5):
        site.store("sensor.adapter", m + 0.2, adapter="motion", synthetic=False, vision_events=True,
                   vehicle_events=False)
        site.store("sensor.zones", m + 0.2, zone="Gate", polygon=SQUARE)
        site.ok(m)
    watched_by(site, ("b-cam",), zones=(), lines=("Kerb",))
    limit(site, GATE, KERB)

    def needs():
        c = site.client("viewer")
        return [c.get(f"/api/{name}").json()["needs_detector"] for name in ("summary", "digest", "progress")]
    assert needs() == [True] * 3
    for m in range(180, -1, -5):  # now b-cam has no line any more
        site.report(m + 0.1, sensor="b-cam")
        site.store("sensor.lines", m + 0.1, sensor="b-cam", count=0)
    cameras.update(site.core, site.now + timedelta(seconds=90))
    assert len(site.client("viewer").get("/api/me").json()["places"]["shown"]) == 1
    assert needs() == [True] * 3


def test_a_place_that_is_missing_is_not_called_no_zone(site):
    """A line is all that is shown; the other may be a zone."""
    watched_by(site, lines=("Kerb",))
    limit(site, LINE, GONE)
    c = site.client("viewer")
    assert "a place cannot be shown" in c.get("/api/digest").json()["lines"][0]
    assert {f["status"] for f in c.get("/api/progress").json()["features"]} == {"not_shown"}


def test_what_a_name_was_before_the_period_does_not_count_in_it(site):
    turning(site, "zone", "line", at=2500, silent=(900, 300), since=4000)
    limit(site, GATE, KERB)
    c = site.client("viewer")
    s = c.get("/api/summary?days=1").json()
    assert (s["coverage"]["state"], [x["sensor_id"] for x in s["coverage"]["sensors"]]) == ("watched", ["a-cam"])
    s = c.get("/api/summary?days=2").json()
    assert (s["coverage"]["state"], len(s["coverage"]["sensors"])) == ("partly", 2)


def test_a_visit_tells_that_a_name_was_a_zone(site):
    """If no description of that time could be read."""
    turning(site, "line", "line")
    limit(site, GATE, KERB)
    c = site.client("viewer")
    assert c.get("/api/summary?days=1").json()["coverage"]["state"] == "watched"
    site.visit(800, "Kerb", "t1", sensor="b-cam")
    assert c.get("/api/summary?days=1").json()["coverage"]["state"] == "partly"


def test_a_visit_tells_it_also_of_a_camera_that_is_on_no_list(site):
    """There may be no room for it, or it came a minute ago."""
    site.store("sensor.lines", 5, sensor="b-cam", zone="Kerb", points=DIAGONAL)
    scope = Scope(COUNTED, viewer_zones=Places((KERB,)))
    was = [_Reader(site.core, site.ago(days=1), site.now, site.now, scope, {})._was(KERB, "zone")]
    site.visit(800, "Kerb", "t1", sensor="b-cam")
    was.append(_Reader(site.core, site.ago(days=1), site.now, site.now, scope, {})._was(KERB, "zone"))
    assert was == [False, True]


def test_what_a_name_is_now_goes_before_the_list_of_the_cameras(site):
    """The list is some minutes behind the reports."""
    turning(site, "line", "line")
    site.report(0.1, "Kerb", sensor="b-cam")
    site.store("sensor.lines", 0.1, sensor="b-cam", count=0)
    limit(site, GATE, KERB)
    assert site.client("viewer").get("/api/summary?days=1").json()["coverage"]["state"] == "partly"


def test_a_missing_place_of_which_nothing_is_known_counts_as_a_zone(site):
    watched_by(site)
    limit(site, GATE, ("pi", "zz-none", "Pool"))
    s = site.client("viewer").get("/api/summary?days=1").json()
    assert s["visits"] is None and s["coverage"]["some_s"] == 0


@pytest.mark.parametrize("what", ["zone", "line"])
def test_that_a_name_was_masked_for_a_while_is_not_told(tmp_path, monkeypatch, what):
    """Its camera did not name it from 900 to 500 minutes ago, or did."""
    now = datetime.now(UTC).replace(microsecond=0)
    stop_clock(monkeypatch, now + timedelta(seconds=10))

    def answers(masks):
        (tmp_path / str(masks)).mkdir()
        s = Site(tmp_path / str(masks), now)
        try:
            other = {"zone": "line", "line": "zone"}[what]
            for m in range(2000, -1, -5):
                s.ok(m)
                if m % 60 == 0:
                    kind = what if m > 500 else other
                    named = not masks or not 900 > m > 500
                    s.report(m + 0.2, "Gate", *(["Kerb"] if named and kind == "zone" else []))
                    s.store("sensor.lines", m + 0.2, count=int(named and kind == "line"))
                    if named and kind == "line":
                        s.store("sensor.lines", m + 0.2, zone="Kerb", points=DIAGONAL)
                    cameras.update(s.core, s.ago(minutes=m))
            cameras.update(s.core, s.now + timedelta(seconds=90))
            save_rules(s, *RULES)
            limit(s, GATE, LINE)
            c = s.client("viewer")
            return {url: said(c.get(address(s, url, f))) for asked in ASKED.values() for url, f in asked
                    if not f}, len(c.get("/api/me").json()["places"]["shown"])
        finally:
            s.core.close()
    (with_, shown), (without, _) = answers(True), answers(False)
    assert [url for url in with_ if with_[url] != without[url]] == [] and shown == 2


# -- places at which nobody can visit -----------------------------------------------------------------------------
@pytest.mark.parametrize("given", [(), (LINE,), (DOOR,), (LINE, DOOR)], ids=["nothing", "a line", "a door", "both"])
def test_without_a_zone_no_visit_is_promised(site, given):
    watched_by(site, lines=("Kerb",))
    site.ok(1, sensor="door")
    site.store("contact.state", 30, sensor="door", zone="Porch", name="door", open=True)
    AuthStore(site.auth).set_user("guest", PW, "viewer", limited=True)
    if given:
        limit(site, *given, name="guest")
    from fastapi.testclient import TestClient
    c = TestClient(site.app, base_url="http://localhost")
    assert c.post("/api/login", json={"username": "guest", "password": PW}, headers=H).status_code == 200
    p = c.get("/api/progress").json()["features"]
    assert [f["status"] for f in p] == ["no_zone"] * 2
    assert not any(f.get("first_result") or f.get("complete_on") for f in p) and "was given no zone" in p[0]["text"]
    d = c.get("/api/digest").json()
    assert d["lines"][0].startswith("Arrivals: not counted") and "given no zone" in d["lines"][0]
    assert "Unusual hours: not known." in d["lines"] and "camera" not in str(d["lines"])
    assert (d["arrivals"], d["visits"]) == (None, None)


def test_no_unusual_hour_is_ruled_out_if_nobody_watched(site):
    watched_by(site, since=4000, until=3000)
    limit(site, GATE)
    lines = [site.client(role).get("/api/digest").json()["lines"] for role in ("viewer", "operator")]
    assert ["Unusual hours: not known." in x for x in lines] == [True, False]


@pytest.mark.parametrize("gone, blanks", [("line", False), ("door", False), ("zone", True), ("both", None)])
def test_only_a_place_with_visits_blanks_them(site, gone, blanks):
    """`both`: it was a zone earlier in the period, and a line before it was gone. Then only that time is not known."""
    for m in range(1000, -1, -5):
        there, zone = m > 60, gone == "zone" or gone == "both" and m > 600
        kerb = there and gone != "door"
        site.report(m + 0.2, "Gate", *(["Kerb"] if kerb and zone else []))
        site.store("sensor.lines", m + 0.2, count=int(kerb and not zone))
        if kerb and not zone:
            site.store("sensor.lines", m + 0.2, zone="Kerb", points=DIAGONAL)
        site.ok(m)
        if m % 60 == 0:
            cameras.update(site.core, site.ago(minutes=m))
    if gone == "door":  # it reports no zone; after a week without one it is not shown
        site.store("contact.state", 9 * 1440, arrived=9 * 1440, sensor="door", zone="Porch", name="door", open=True)
        site.store("sensor.health", 1, sensor="door", state="ok")
    place = DOOR if gone == "door" else LINE
    limit(site, GATE, place)
    c = site.client("viewer")
    assert len(c.get("/api/me").json()["places"]["shown"]) == 1
    s, p = c.get("/api/summary?days=1").json(), c.get("/api/progress").json()["features"]
    if blanks is None:
        assert (s["visits"], p[0]["status"] == "not_shown") == (0, False)
        assert 35000 < s["coverage"]["some_s"] < 37000 and s["coverage"]["watched_s"] < 37000
    elif blanks:
        assert s["visits"] is None and s["coverage"]["some_s"] == 0 and p[0]["status"] == "not_shown"
    else:
        assert s["visits"] == 0 and s["coverage"]["some_s"] > 50000 and p[0]["status"] != "not_shown"
    # the list of all that was seen there is not complete either way
    cover = c.get(f"/api/history?{query(site)}").json()["coverage"]
    assert "place_not_shown" in {g["reason"] for g in cover["gaps"]}


@pytest.mark.parametrize("adapters, needed", [
    ({"a-cam": False}, True), ({"a-cam": True}, False), ({"a-cam": False, "b-cam": True}, True),
    ({"a-cam": True, "b-cam": False}, False)])
def test_whether_a_detector_is_needed_goes_by_its_own_cameras(site, adapters, needed):
    for m in range(400, -1, -5):
        for sensor, can in adapters.items():
            site.store("sensor.adapter", m + 0.2, sensor=sensor, adapter="motion", synthetic=False, vision_events=True,
                       vehicle_events=can)
            site.store("sensor.zones", m + 0.2, sensor=sensor, zone="Gate", polygon=SQUARE)
            site.ok(m, sensor=sensor)
    cameras.update(site.core, site.now + timedelta(seconds=90))
    limit(site, GATE)
    c = site.client("viewer")

    def said_to_need():
        return [c.get(f"/api/{name}").json()["needs_detector"] for name in ("summary", "digest", "progress")]
    assert said_to_need() == [needed] * 3
    limit(site, GONE)
    c = site.client("viewer")
    assert said_to_need() == [False] * 3, "of the place that is not shown it is not known"


def test_the_first_run_is_about_its_own_sensors(site):
    watched_by(site)
    watched_by(site, ("b-cam",), simulated=True)
    for sensor in ("a-cam", "zz-po"):
        site.store("weather.observation", 0, sensor=sensor, temp_c=5.0)

    def told(*places):
        if store.places_of("viewer") != EVERYWHERE:
            Limits(store).lift("viewer")
        limit(site, *places)
        r = site.client("viewer").get("/api/first-run").json()
        assert r["next_step"] == "none"
        return r["state"], r["sensors"]["real"], r["sensors"]["simulated"]
    store = AuthStore(site.auth)
    other = ("pi", "b-cam", "Gate")
    assert told(GATE) == ("real", 1, 0)
    assert told(other) == ("simulated", 0, 1)
    assert told(GATE, other) == ("mixed", 1, 1)
    assert told() == ("empty", 0, 0)
    assert told(other, GONE) == ("simulated", None, 1), "that some of it is simulated is true"
    assert told(GATE, other, GONE) == ("mixed", 1, 1)


def test_a_camera_that_fell_silent_is_not_reporting(site):
    """Whatever else it or another one sends."""
    for m in range(400, 30, -5):
        site.report(m + 0.2, "Gate")
        site.ok(m)
    watched_by(site, ("b-cam",))
    site.store("weather.observation", 1, temp_c=5.0)
    site.ok(1, zone="Kerb")  # no node names a zone here; if one did, it would tell of that one
    limit(site, GATE)
    r = site.client("viewer").get("/api/first-run").json()
    assert r["state"] == "silent" and r["sensors"] == {"real": 0, "simulated": 0}


def test_the_newest_events_are_the_newest_of_its_places(three):
    """The limit counts only those."""
    for m in range(50):
        three.store("vision.person.entered", 1 + m / 100, zone="zz-Yard", track_id="t")
    c = three.client("viewer")
    assert sorted(e["zone"] for e in c.get("/api/events?limit=3").json()) == ["Gate", "Kerb", "Kerb"]
    for t in ("audit.privacy_drop", "sensor.health", "sensor.adapter", "sensor.zones", "node.status"):
        assert c.get(f"/api/events?type={t}").json() == []


def test_the_report_names_its_total(three):
    """It is no total of the site. Everybody else's file is as it was."""
    c = three.client("viewer")
    rows = report_of(c, three)
    assert {r["figures"] for r in rows} == {"places"} and {r["zone"] for r in rows} == {"", "Gate", "Kerb"}
    # of all days: what was stored a few minutes ago is of yesterday just after midnight
    assert sum(int(r["people"] or 0) for r in rows if r["area"] == "site") == 1
    assert {r["figures"] for r in report_of(three.client("operator"), three)} == {"all"}
    Limits(AuthStore(three.auth)).lift("viewer")
    assert {r["figures"] for r in report_of(three.client("viewer"), three)} == {"limited"}


def test_no_weather_in_any_figure(site):
    """Not even that it is known: an account that is not limited is told the days."""
    watched_by(site)
    for m in range(400, 0, -30):
        site.store("weather.observation", m, sensor="wx", temp_c=5.0, raining=True, simulated=True)
    site.visit(20, "Gate", "t1")
    told = [site.client("viewer").get(f"/api/{name}").json() for name in ("summary", "progress")]
    assert "weather" in told[0] and told[0]["provenance"]["mixed"] and told[1]["provenance"]["mixed"]
    assert "rain_comparison" in str(told[1])
    limit(site, GATE)
    told = [site.client("viewer").get(f"/api/{name}").json() for name in ("summary", "progress")]
    assert not any(t["provenance"]["mixed"] for t in told) and "weather" not in told[0]
    assert not any(word in str(told) for word in ("rain", "wet", "dry", "Rain"))


def test_nothing_is_kept_from_one_answer_to_the_next(three):
    """No answer says that it is the same as before, and none may be kept."""
    c = three.client("viewer")
    for path in ASKED:
        for url, filters in ASKED[path][:1]:
            first = c.get(address(three, url, filters))
            again = c.get(address(three, url, filters), headers={
                "If-None-Match": first.headers.get("etag", "*"), "If-Modified-Since": "Fri, 01 Jan 2038 00:00:00 GMT"})
            assert (first.status_code, again.status_code) == (200, 200), url
            assert first.headers["cache-control"] == "no-store" and "etag" not in first.headers


# -- while an admin changes something ---------------------------------------------------------------------------
CHANGES = {"deleted": lambda store: store.delete_user("viewer"),
           "unlimited": lambda store: Limits(store).lift("viewer"),
           "place taken": lambda store: Limits(store).change("viewer", remove=[LINE]),
           "place given": lambda store: Limits(store).change("viewer", [("pi", "a-cam", "Yard")]),
           "new password": lambda store: store.set_user("viewer", PW + "2", "viewer")}


@pytest.fixture
def busy(site):
    """A viewer sees three events here, and with the gate alone two."""
    site.report(5, "Gate", "Yard")
    site.store("sensor.lines", 5, zone="Kerb", points=DIAGONAL)
    site.visit(4, "Gate", "t1")
    site.store("vision.motion.detected", 3, area_fraction=0.1)
    return site


def session_of(site):
    store = AuthStore(site.auth)
    store.attempt("ip", "viewer")
    return store.login("viewer", PW, "ip")


@pytest.mark.parametrize("change", CHANGES)
def test_a_change_just_after_the_session_was_read(busy, monkeypatch, change):
    """What the request goes by was read at once: nothing that happens then makes it one that sees more."""
    limit(busy, GATE, LINE)
    store, c = AuthStore(busy.auth), busy.client("viewer")
    session = dict(c.cookies)
    real = AuthStore.who

    def then(self, *args):
        got = real(self, *args)
        if not done and got:
            done.append(CHANGES[change](store) or True)
        return got
    monkeypatch.setattr(AuthStore, "who", then)
    for url in ("/api/sensors", "/api/attention", f"/api/history?{query(busy)}", "/api/me"):
        done = []
        got = c.get(url)
        assert done and got.status_code in (200, 401, 403)
        if got.status_code == 200:
            assert got.json().get("total") == 2 or url == "/api/me" and "places" in got.json(), (url, got.text)
        assert c.get(url).status_code == 401, "and the next one is over"
        done = [True]
        store.set_user("viewer", PW, "viewer")
        if store.places_of("viewer") != {GATE, LINE}:
            Limits(store).lift("viewer")
            limit(busy, GATE, LINE)
        c = busy.client("viewer")
        assert dict(c.cookies) != session


@pytest.mark.parametrize("change", CHANGES)
def test_a_race_with_every_change(busy, change):
    """Two threads ask all the time while an admin changes the account."""
    store, wrong, stop = AuthStore(busy.auth), [], threading.Event()
    token = [""]

    def asks():
        from fastapi.testclient import TestClient
        c = TestClient(busy.app, base_url="http://localhost")
        while not stop.is_set():
            head = {"cookie": f"sw_session={token[0]}"}
            for url, count in (("/api/first-run", lambda r: r["events_24h"]["real"]), ("/api/sensors", lambda r: None),
                               ("/api/summary?days=1", lambda r: r["provenance"]["real"]),
                               (f"/api/history?{query(busy)}", lambda r: r["total"])):
                got = c.get(url, headers=head)
                if got.status_code == 200 and count(got.json()) != 2 or got.status_code > 403:
                    wrong.append((url, got.status_code, got.text[:200]))
    threads = [threading.Thread(target=asks) for _ in range(2)]
    try:
        for n in range(40 if change in ("deleted", "unlimited") else 8):
            store.set_user("viewer", PW, "viewer")
            limit(busy, GATE, LINE)
            token[0] = session_of(busy)
            if n == 0:
                for t in threads:
                    t.start()
            stop.wait(0.03 + n % 7 / 300)
            CHANGES[change](store)
    finally:
        stop.set()
        for t in threads:
            t.join()
    assert wrong == []


def test_an_ordinary_session_ends_when_the_account_is_limited(busy):
    store, seen, stop = AuthStore(busy.auth), [], threading.Event()
    c = busy.client("viewer")

    def asks():
        while not stop.is_set():
            seen.append(c.get(f"/api/history?{query(busy)}"))
    t = threading.Thread(target=asks)
    t.start()
    stop.wait(0.2)
    Limits(store).change("viewer", [GATE])
    after = c.get("/api/sensors").status_code
    stop.set()
    t.join()
    assert after == 401 and {r.status_code for r in seen} <= {200, 401}
    assert {r.json()["total"] for r in seen if r.status_code == 200} == {3}, "all of the one or nothing"


def test_nothing_that_is_missing_means_everywhere(accounts):
    limits(accounts).change("vic", [GATE])
    page = accounts.login("vic").client
    token = page.cookies["sw_session"]
    assert accounts.auth.who(token) == ("vic", "viewer", {GATE})
    accounts.run("DELETE FROM places")
    assert accounts.auth.who(token) == ("vic", "viewer", set()) and page.get("/api/sensors").status_code == 403
    accounts.run("DELETE FROM limited")
    assert accounts.auth.who(token) is None and page.get("/api/sensors").status_code == 401
    for name in ("nobody", ""):
        with pytest.raises(LookupError):
            accounts.auth.places_of(name)
    assert accounts.auth.who("") is accounts.auth.who("lim.") is None
    ordinary = accounts.login("bob").client.cookies["sw_session"]
    assert accounts.auth.who(ordinary) == ("bob", "admin", EVERYWHERE)
    accounts.run("INSERT INTO limited VALUES ('bob', x'00')")
    assert accounts.auth.who(ordinary) is None


def test_places_without_the_row_that_says_so_still_limit(accounts):
    """A damaged file. Whether the stored hash is inverted is not known, so nobody can sign in until it is mended."""
    limits(accounts).change("vic", [GATE])
    page = accounts.login("vic").client
    accounts.run("DELETE FROM limited")
    assert accounts.auth.places_of("vic") == {GATE} and accounts.auth.shut("vic")
    assert page.get("/api/me").status_code == accounts.login("vic").status_code == 401
    assert accounts.audited("auth.shut", "auth.failed") == [("auth.shut", {"user": "vic", "from": "testclient"})]
    listed = {a["name"]: a for a in accounts.login("ada").client.get("/api/accounts").json()["accounts"]}
    assert (listed["vic"]["places"], listed["vic"]["shut"]) == (1, True)
    before = [accounts.rows(t) for t in ("users", "places")]
    for change in (lambda: limits(accounts).change("vic", [GATE]), lambda: limits(accounts).change("vic", (), [GATE]),
                   lambda: limits(accounts).lift("vic")):
        with pytest.raises(ValueError, match="file is damaged: vic .*`add vic --role viewer`"):
            change()
    assert [accounts.rows(t) for t in ("users", "places")] == before
    accounts.auth.set_user("vic", PW, "viewer")
    page = accounts.login("vic").client
    assert works(page) and page.get("/api/sensors").status_code == 403
    assert accounts.auth.places_of("vic") == {GATE} and not accounts.auth.shut("vic")


def test_an_ordinary_account_with_places_that_were_left(accounts):
    """The hash is as it was, but with places it is not an account that sees everything."""
    page = accounts.login("vic").client
    accounts.run("INSERT INTO places VALUES ('vic', ?, ?, ?)", *GATE)
    assert page.get("/api/sensors").status_code == accounts.login("vic").status_code == 401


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
    assert page.get("/api/sensors").status_code == 403
    assert accounts.login("vic", password="another password").status_code == 401
    assert limits(accounts).change("vic", [GATE, LINE], [DOOR]) == (False, {LINE}, {DOOR})
    assert not works(page) and accounts.auth.places_of("vic") == {GATE, LINE}
    page = accounts.login("vic").client
    assert limits(accounts).lift("vic") is True and limits(accounts).lift("vic") is False
    assert not works(page) and accounts.rows("users") == before, "byte for byte"
    assert accounts.rows("limited") == accounts.rows("places") == []
    page = accounts.login("vic").client
    assert page.get("/api/sensors").status_code == 200 and "." not in page.cookies["sw_session"]


def test_a_change_is_about_one_account(accounts):
    """Also if its name begins like another, or differs only in upper and lower case."""
    names = ("vic", "Vic", "vi")
    for name in names:
        accounts.auth.set_user(name, PW, "viewer")
        limits(accounts).change(name, [GATE, DOOR])
    pages = {name: accounts.login(name).client for name in (*names, "ada")}

    def state():
        return {name: (works(page), accounts.auth.places_of(name)) for name, page in pages.items()}
    expected = {name: (True, {GATE, DOOR}) for name in names} | {"ada": (True, EVERYWHERE)}
    assert state() == expected
    for name, (add, remove), left in (("vi", ([], [DOOR]), {GATE}), ("vic", ([LINE], []), {GATE, DOOR, LINE}),
                                      ("Vic", ([], [GATE]), {DOOR})):
        limits(accounts).change(name, add, remove)
        expected[name] = (False, left)
        assert state() == expected
    limits(accounts).lift("vic")
    expected["vic"] = (False, EVERYWHERE)
    assert state() == expected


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
    assert works(page) and page.get("/api/sensors").status_code == 403
    assert accounts.auth.places_of("vic") == {GATE}
    assert limits(accounts).lift("vic")
    assert accounts.login("vic", password=PW + "2").client.get("/api/sensors").status_code == 200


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
    assert accounts.login("vic").client.get("/api/sensors").status_code == 200


def test_limited_from_its_first_moment(accounts):
    accounts.auth.set_user("new", PW, "viewer", limited=True)
    assert accounts.auth.places_of("new") == frozenset()
    page = accounts.login("new").client
    assert works(page) and page.get("/api/sensors").status_code == 403


def test_the_second_step_of_a_limited_account(accounts):
    limits(accounts).change("vic", [GATE])
    page, key, codes = accounts.turn_on("vic")
    assert works(page) and page.get("/api/sensors").status_code == 403
    assert accounts.login("vic").json()["need"] == "code"
    assert works(accounts.login("vic", accounts.code(key)).client)
    page = accounts.login("vic", codes[0]).client
    assert works(page) and page.cookies["sw_session"].startswith("lim.")
    more = page.post("/api/account/recovery-codes", json={"password": PW, "code": accounts.next_code(key)}, headers=H)
    assert len(more.json()["codes"]) == 8
    limits(accounts).lift("vic")  # which leaves the second step on
    assert accounts.login("vic").json()["need"] == "code"
    page = accounts.login("vic", more.json()["codes"][0]).client
    assert page.get("/api/sensors").status_code == 200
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
    assert accounts.auth.places_of("vic") == (EVERYWHERE if way == "lift" else {GATE, LINE})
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
    assert accounts.login("vic", password=PW + "3").client.get("/api/sensors").status_code == 403
    older("-m", "signalweave_api.users", "add", "vic", "--db", accounts.file, input=f"{PW}4\n")
    assert limits(accounts).lift("vic")
    assert accounts.login("vic", password=PW + "4").client.get("/api/sensors").status_code == 200


@pytest.mark.parametrize("role", ["viewer", "admin"])
def test_a_password_that_an_older_version_set(accounts, role):
    """As that version writes it, for a checkout without the history."""
    limits(accounts).change("vic", [GATE])
    page, salt = accounts.login("vic").client, b"0123456789abcdef"
    accounts.run("INSERT OR REPLACE INTO users VALUES ('vic', ?, ?, ?)", role, salt,
                 hashlib.scrypt((PW + "2").encode(), salt=salt, n=2**14, r=8, p=1, dklen=32))
    assert accounts.auth.shut("vic") and not accounts.auth.shut("ada") and not accounts.auth.shut("nobody")
    for password in (PW, PW + "2"):
        assert accounts.login("vic", password=password).status_code == 401
    assert accounts.login("nobody").status_code == accounts.login("ada", password="another password").status_code == 401
    assert accounts.audited("auth.shut", "auth.failed") == [
        ("auth.shut", {"user": "vic", "from": "testclient"})] * 2 + [("auth.failed", {"from": "testclient"})] * 2
    accounts.run("DELETE FROM failures")
    listed = {a["name"]: a for a in accounts.login("ada").client.get("/api/accounts").json()["accounts"]}
    assert listed["vic"]["shut"] is True and [n for n, a in listed.items() if "shut" in a] == ["vic"]
    assert page.get("/api/sensors").status_code == 403, "a session from before goes on, as limited as it was"
    accounts.auth.set_user("vic", PW + "3", "viewer")
    assert not accounts.auth.shut("vic") and accounts.auth.places_of("vic") == {GATE}
    page = accounts.login("vic", password=PW + "3").client
    assert works(page) and page.get("/api/sensors").status_code == 403


def test_accounts_of_an_older_version_are_not_limited(tmp_path, older, snapshot_tool):  # noqa: F811
    file = tmp_path / "their.db"
    older("-m", "signalweave_api.users", "add", "vic", "--db", file, input=f"{PW}\n")
    assert snapshot_tool.snapshot(file, tmp_path / "copy.db", accounts=True)[:2] == (1, 0)
    assert older("-c", su.LIMITS_LOST.replace("/data/auth.db", str(file))).strip() == "0"
    store = AuthStore(str(file))
    assert store.places_of("vic") == EVERYWHERE and store.attempt("ip", "vic")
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
    assert "signed out" in said and "has 2 records" in said
    sees, rest = said.split("Not given:")
    assert "  pi  a-cam  Gate\n  pi  a-cam  Kerb\n" in sees and rest.strip() == "pi  a-cam  Yard"
    assert "Kerb" not in run("places", "viewer", "--remove", *LINE).split("Not given:")[0]
    for more in (["--add", *GATE], ["--limited"]):
        c = site.client("viewer")
        assert "Nothing was changed" in run("places", "viewer", *more) and works(c), "it is so already"
    assert audited(site) == [
        ("account.limited", {"user": "viewer", **BY}),
        ("account.places", {"user": "viewer", "added": ["pi/a-cam/Gate", "pi/a-cam/Kerb"], **BY}),
        ("account.places", {"user": "viewer", "taken": ["pi/a-cam/Kerb"], **BY})]
    said = run("places", "operator")
    assert "operator is not limited" in said and "Only a viewer" in said and "can be given" not in said
    assert "sees all that viewers see" in run("places", "viewer", "--unlimited")
    assert audited(site)[-1] == ("account.unlimited", {"user": "viewer", **BY})
    assert "not limited" in run("places", "viewer", "--unlimited", fails=True)


@COMMAND
def test_the_command_tells_accounts_apart(three, run):
    for name, given in THREE.items():
        sees = run("places", name).split("Not given:")[0]
        assert sees.splitlines() == [f"{name} sees only:", *("  " + "  ".join(p) for p in sorted(given))]
        assert run("add", name, password=PW).splitlines()[2:] == ["  " + "  ".join(p) for p in sorted(given)]


@COMMAND
def test_the_command_on_a_damaged_file(site, run):
    run("places", "viewer", "--add", *GATE)
    with sqlite3.connect(site.auth) as db:
        db.execute("DELETE FROM limited")
    assert "Nobody can sign in as viewer" in (said := run("places", "viewer")) and "file is damaged" in said
    assert "`add viewer --role viewer`" in said and "--unlimited" not in said, "that would be refused"
    for more in (["--add", *GATE], ["--limited"], ["--unlimited"]):
        said = run("places", "viewer", *more, fails=True)
        assert "file is damaged" in said and "`add viewer --role viewer`" in said and "disk" not in said
    assert "take the limit away" in run("add", "viewer", "--role", "admin", password=PW, fails=True)
    said = run("add", "viewer", password=PW)
    assert "sees only the places it is given" in said and "  pi  a-cam  Gate" in said
    assert "Nobody can sign in" not in run("places", "viewer")
    run("places", "viewer", "--unlimited")


@COMMAND
def test_only_what_viewers_are_shown_can_be_given(site, run):
    said = run("places", "viewer", "--add", "pi", "a-cam", "Gaet", "--add", *GATE, fails=True)
    assert "Nothing was changed" in said and "Gaet" in said and "  pi  a-cam  Yard" in said
    said = run("places", "viewer", "--add", *GATE, core="/nowhere/core.db", fails=True)
    assert "could not be read" in said and AuthStore(site.auth).places_of("viewer") == EVERYWHERE
    assert "only a viewer" in run("places", "admin", "--limited", fails=True)
    assert "no account" in run("places", "ghost", fails=True)
    assert "goes alone" in run("places", "viewer", "--unlimited", "--limited", fails=True)
    for more in (["--unlimited"], ["--add", *GATE], ["--remove", *GATE]):
        run("add", "viewer", *more, fails=True)
    run("delete", "viewer", "--limited", fails=True)
    assert audited(site) == [] and AuthStore(site.auth).places_of("viewer") == EVERYWHERE
    run("places", "viewer", "--add", *GATE)
    said = run("places", "viewer", "--remove", *GATE, core="/nowhere/core.db")
    assert "  none" in said and "not in the audit log" in said, "to take away needs no events database"
    run("places", "viewer", "--add", "pi", "a-cam", "Yard")
    site.report(1, "Gate")
    assert "not shown to any viewer now:\n  pi  a-cam  Yard" in run("places", "viewer")


@COMMAND
def test_what_cannot_be_taken_away_changes_nothing(site, run):
    c, store = site.client("viewer"), AuthStore(site.auth)
    assert "is not limited" in run("places", "viewer", "--remove", *GATE, fails=True)
    assert store.places_of("viewer") == EVERYWHERE and c.get("/api/sensors").status_code == 200
    run("places", "viewer", "--add", *GATE)
    c = site.client("viewer")
    said = run("places", "viewer", "--add", *LINE, "--remove", *GONE, fails=True)
    assert "was not given pi  a-cam  Pool" in said
    for more in (["--add", *GATE, "--remove", *GATE], ["--add", *LINE, "--remove", *LINE]):
        assert "at once" in run("places", "viewer", *more, fails=True)
    assert store.places_of("viewer") == {GATE} and works(c) and len(audited(site)) == 2


@COMMAND
def test_what_could_not_be_checked_is_not_said(site, run):
    said = run("places", "viewer", core="/nowhere/core.db", fails=True)
    assert "not checked" in said and "These can be given" not in said
    run("places", "viewer", "--add", *GATE)
    said = run("places", "viewer", core="/nowhere/core.db", fails=True)
    assert "not checked" in said and "sees only" not in said and "was given:\n  pi  a-cam  Gate" in said


@COMMAND
def test_an_account_that_an_older_version_changed(site, run):
    store = AuthStore(site.auth)

    def older(role):
        with sqlite3.connect(site.auth) as db:
            db.execute("UPDATE users SET role=?, salt=x'01', hash=x'02' WHERE name='viewer'", (role,))
    run("places", "viewer", "--add", *GATE)
    assert "Nobody can sign in" not in run("places", "viewer") + run("second-steps")
    older("viewer")
    said = run("places", "viewer")
    assert "Nobody can sign in as viewer" in said and "`add viewer`" in said and "--unlimited" in said
    assert "viewer  (nobody can sign in" in run("second-steps")
    said = run("add", "viewer", password=PW)
    assert "It has these, from before" in said and "  pi  a-cam  Gate" in said
    assert not store.shut("viewer") and "Nobody can sign in" not in run("places", "viewer")
    older("admin")
    said = run("places", "viewer")
    assert "`add viewer --role viewer`" in said and "all that an admin sees" in said and "damaged" not in said
    said = run("places", "viewer", "--unlimited")
    assert "sees all that an admin sees" in said and "viewers" not in said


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
    assert "The audit log has a record of it." in run("add", "bob", password=PW)
    assert "The audit log has 2 records of it." in run("add", "bob", "--limited", password=PW)
    assert "The audit log has a record of it." in run("add", "bob", "--limited", password=PW)
    run("places", "bob", "--unlimited")
    assert "role operator (was viewer)" in run("add", "bob", "--role", "operator", password=PW)
    new = {"user": "bob", "role": "viewer", **BY}
    assert audited(site)[3:] == [
        ("account.added", new), ("account.password", new), ("account.limited", {"user": "bob", **BY}),
        ("account.password", new), ("account.unlimited", {"user": "bob", **BY}),
        ("account.role", {**new, "role": "operator", "was": "viewer"}),
        ("account.password", {**new, "role": "operator"})]

