"""Every answer that carries the coverage says the same of the same time, to the same role (ADR-0029): the summary, the
digest, the history, the export, the history of alerts and Home Assistant. One made-up site has an outage, a deletion, a
stretch that expired, a camera that was removed, and a clock that was wrong."""
import csv
import io
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("fastapi")
from coverage_site import D, H, M, Site, adds_up
from fastapi.testclient import TestClient
from signalweave_api import app as app_module
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService, cameras, homeassistant
from signalweave_core.alertrules import AlertRules
from signalweave_events import format_ts, parse_ts

UTC = timezone.utc
PW = "correct horse battery"
HEADER = {"x-signalweave": "1"}
CAR = "vision.vehicle.entered"
RULE = {"kind": "activity", "type": CAR, "zone": None, "days": [0, 1, 2, 3, 4, 5, 6], "start": 0, "end": 0,
        "source": "all", "cooldown": 30, "enabled": True}
SAID = ("since", "until", "state", "length_s", "watched_s", "not_watched_s", "unknown_s", "some_s", "known_from",
        "changes_from", "gaps", "sensors", "changes", "losses", "may_change")


@pytest.fixture(scope="module", params=[datetime(2026, 12, 20, 15, 20, tzinfo=UTC),
                                        datetime(2026, 12, 20, 0, 4, tzinfo=UTC)], ids=["afternoon", "past midnight"])
def ask(request, tmp_path_factory):
    path, now = tmp_path_factory.mktemp("agree"), request.param
    db, auth = str(path / "core.db"), str(path / "auth.db")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    core = CoreService(db, node_rate=0)
    core.throwaway_data()
    site = Site(core=core)
    first = now - 100 * D
    often = {"every": 14 * M}
    site.beats(first, now - 20 * D, **often)
    site.beats(now - 20 * D + 10 * H, now - 12 * D, **often)
    # booted offline with a clock that was five hours behind; the reports came once it was right again
    site.beats(now - 12 * D + H, now - 12 * D + 4 * H, off=-5, came=now - 12 * D + 5 * H, started=True, **often)
    site.beats(now - 12 * D + 5 * H + M, now - 10 * H, **often)
    site.beats(now - 6 * H, now - M)
    site.beats(first, now - 40 * D, sensor="old", **often)
    for sensor in ("porch", "old"):
        site.describe(first, "Drive", sensor=sensor)
    for when in (now - 60 * D, now - 7 * D - H, now - 3 * H):
        site.car(when)
    site.look(now)
    cameras.remove(core, "n1", "old", None, now, "ann")
    assert core.delete_events(now, "ann", since=format_ts(now - 7 * D - 2 * H), until=format_ts(now - 7 * D),
                              prefix="vision.") == 1
    AlertRules(core).save(RULE, now, now, "ann")
    users, app = AuthStore(auth), create_app(db, auth, secure_cookie=False)
    clients = {}
    for role in ("admin", "viewer"):
        users.set_user(role, PW, role)
        clients[role] = TestClient(app, base_url="http://localhost")
        clients[role].post("/api/login", json={"username": role, "password": PW}, headers=HEADER).raise_for_status()

    def get(role, route, **params):
        return clients[role].get(route, params={"tz": "UTC", **params}).raise_for_status()
    get.core, get.now = core, now
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(app_module, "datetime", Clock)
        yield get
    core.close()


def same(one, other):
    assert {k: one[k] for k in SAID} == {k: other[k] for k in SAID}


def history(ask, role, period, **more):
    """What the history says of the period of another answer."""
    return ask(role, "/api/history", since=period["since"], until=period["until"], type=CAR, **more).json()["coverage"]


def test_the_site_has_every_kind_of_gap(ask):
    told = ask("admin", "/api/summary", days=100).json()["coverage"]
    adds_up(told)
    assert {g["reason"] for g in told["gaps"]} >= {"silent", "deleted", "expired", "clock"}
    assert "removed" in {c["what"] for c in told["changes"]} and told["state"] == "partly"
    viewer = ask("viewer", "/api/summary", days=100).json()["coverage"]
    assert {g["reason"] for g in viewer["gaps"]} >= {"silent", "expired", "other"}


@pytest.mark.parametrize("role", ["admin", "viewer"])
@pytest.mark.parametrize("days", [1, 15, 30, 100])
def test_the_summary_and_the_history_agree(ask, role, days):
    told = ask(role, "/api/summary", days=days).json()["coverage"]
    same(told, history(ask, role, told))


@pytest.mark.parametrize("role", ["admin", "viewer"])
def test_each_day_of_the_summary_is_that_day_in_the_history(ask, role):
    days = ask(role, "/api/summary", days=30).json()["coverage"]["days"]
    states = set()
    for day, told in list(days.items())[1:-1]:  # the first is cut, the last is not over
        alone = ask(role, "/api/history", day=day, type=CAR).json()["coverage"]
        assert {k: alone[k] for k in told if k != "over"} == {k: v for k, v in told.items() if k != "over"}, day
        states.add(told["state"])
    assert {"watched", "partly"} <= states


@pytest.mark.parametrize("role", ["admin", "viewer"])
def test_the_digest_and_the_history_agree(ask, role):
    told = ask(role, "/api/digest").json()["coverage"]
    assert told["not_watched_s"] > 0
    same(told, history(ask, role, told))


@pytest.mark.parametrize("role", ["admin", "viewer"])
@pytest.mark.parametrize("days", [1, 30, 90])
def test_the_history_of_alerts_and_that_of_events_agree(ask, role, days):
    told = ask(role, "/api/alerts/history", days=days).json()["coverage"]
    same(told, history(ask, role, told))


def test_the_export_and_the_history_agree(ask):
    period = ask("admin", "/api/summary", days=100).json()["coverage"]
    told = history(ask, "admin", period)
    asked = {"since": period["since"], "until": period["until"], "type": CAR, "coverage": "rows"}
    answer = ask("admin", "/api/export", **asked)
    assert answer.headers["x-signalweave-coverage"] == \
        f"{told['state']}; watched_s={told['watched_s']}; length_s={told['length_s']}"
    lines = [json.loads(line) for line in answer.text.splitlines()]
    head = lines[0]["metadata"]
    assert {k: head[k] for k in ("state", "watched_s", "unknown_s", "known_from")} == \
        {k: told[k] for k in ("state", "watched_s", "unknown_s", "known_from")}
    gaps = [(x["timestamp"], x["metadata"]["until"], x["metadata"]["reason"], x["sensor_id"]) for x in lines
            if x["event_type"] == "coverage.gap"]
    assert gaps == [(g["from"], g["to"], g["reason"], s["sensor_id"]) for g in told["gaps"][::-1] for s in g["sensors"]]
    table = list(csv.DictReader(io.StringIO(ask("admin", "/api/export", format="csv", **asked).text)))
    assert [r["time_utc"] for r in table] == [x["timestamp"] for x in lines]


def test_home_assistant_agrees_with_the_history_of_today(ask):
    now = ask.now
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    states = dict(homeassistant.messages(ask.core, now, ZoneInfo("UTC")))
    told = history(ask, "admin", {"since": format_ts(midnight), "until": format_ts(now)})
    assert states[f"{homeassistant.PREFIX}/arrivals_coverage"] == told["state"]
    today = ask("admin", "/api/summary").json()["coverage"]["days"]
    assert today[midnight.date().isoformat()]["state"] == told["state"]


def test_the_period_of_the_digest_is_whole_hours(ask):
    told = ask("admin", "/api/digest").json()["coverage"]
    assert parse_ts(told["until"]) - parse_ts(told["since"]) == timedelta(days=1)
