"""Seeded fuzzing of every API route that takes a body, query or path parameter.

Invariants: never a 500, never a traceback or exception text in the body, no write on a refused request,
no unbounded work (each call is time-boxed). hypothesis is not a project dependency: a seeded generator is used.
"""
import json
import os
import random
import shutil
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService
from signalweave_events import format_ts, make_event
from signalweave_sim import Scenario, run_scenario
from test_route_roles import ASK_THE_PASSWORD

pytestmark = pytest.mark.sqlite_only("each fuzz case copies the seeded SQLite file and snapshots tables via sqlite3")

ROLES = ("viewer", "operator", "admin")
PW = "correct horse battery"
H = {"x-signalweave": "1"}
START = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=2)
SEED = os.environ.get("SW_FUZZ_SEED", "20260619")
CALLS = int(os.environ.get("SW_FUZZ_CALLS", "15"))  # per route; raise it (and SW_FUZZ_SEED) for a longer hunt
BUDGET_S = 3.0  # one call
WRITE_TABLES = ("events", "audit", "settings", "node_commands", "node_command_meta", "presence_withdrawals",
                "attention_issues", "attention_ignored", "attention_maintenance", "attention_forgotten")

NASTY_STR = ["", " ", "x" * 5000, "a" * 70, "\x00", "\x1b[31m", "\r\n", "%00", "../../etc/passwd", "..\\..", "a/b",
             "a?b#c", "%2e%2e%2f", "‮", "😀", "é" * 40, "'; DROP TABLE events;--", "{{7*7}}", "<script>",
             "null", "NaN", "Infinity", "-1", "1e999", "all", "real", "simulated", "UTC", "Europe/Berlin", "Nowhere/X",
             "vision.", "rf.", "sensor.adapter", "delete", "forget", "level", "standard", "minimal"]
NASTY_NUM = [0, -1, 1, 2, 10**6, 10**18, 2**63, -2**63, 10**400, 1.5, -0.0, 1e308, float("inf"), float("-inf"),
             float("nan"), True, False, None]
TIMES = ["2026-01-01T00:00:00Z", "2026-01-01T00:00:00", "2026-01-01T00:00:00+02:00", "0001-01-01T00:00:00Z",
         "9999-12-31T23:59:59Z", "1970-01-01T00:00:00Z", "2026-13-45T99:99:99Z", "2026-02-30T00:00:00Z",
         "2026-01-01 00:00:00Z", "yesterday", "", "2026-01-01T00:00:00.123456789Z", "20260101T000000Z",
         "-0001-01-01T00:00:00Z", "2026-01-01T00:00:60Z", "99999999999999999999"]
IDS = ["pi", "node-1", "a", "a" * 41, "A", "../x", "x/../y", "a%2fb", "a b", "\x00", "node\n", "", "cam", "camera-1",
       "x" * 300, "é", "pico", "sim"]


def junk(rng: random.Random, depth: int = 0):
    kind = rng.randrange(8 if depth < 3 else 5)
    if kind == 0:
        return rng.choice(NASTY_STR)
    if kind == 1:
        return rng.choice(NASTY_NUM)
    if kind == 2:
        return rng.choice(TIMES)
    if kind == 3:
        return rng.choice(IDS)
    if kind == 4:
        return rng.choice([[], {}, "", None])
    if kind == 5:
        return [junk(rng, depth + 1) for _ in range(rng.randrange(0, 6))]
    if kind == 6:
        return {rng.choice(NASTY_STR[:20]): junk(rng, depth + 1) for _ in range(rng.randrange(0, 4))}
    return [rng.uniform(-2, 2) for _ in range(rng.choice([0, 3, 6, 100, 5000]))]


def query_value(rng: random.Random) -> str:
    v = junk(rng)
    out = v if isinstance(v, str) else json.dumps(v) if rng.random() < 0.7 else str(v)
    return out[:1500]


def body_of(rng: random.Random, keys: tuple[str, ...]) -> object:
    roll = rng.random()
    if roll < 0.08:
        return junk(rng)  # not an object at all
    out: dict = {}
    for k in keys:
        if rng.random() < 0.8:  # sometimes missing
            out[k] = junk(rng)
    for _ in range(rng.choice([0, 0, 1, 3])):  # extra keys
        out[rng.choice(NASTY_STR[:20] + ["extra", "__proto__", "id", "role"])] = junk(rng)
    return out


RULE_KEYS = ("kind", "type", "zone", "days", "start", "end", "source", "cooldown", "enabled", "level")
# route -> (method, path template, query names, body keys, path params, role)
ROUTES = [
    ("GET", "/api/events", ("type", "prefix", "limit", "coverage"), (), (), "viewer"),
    ("GET", "/api/summary", ("days", "tz", "source"), (), (), "viewer"),
    ("GET", "/api/digest", ("tz", "hours", "source"), (), (), "viewer"),
    ("GET", "/api/progress", ("days", "tz", "source"), (), (), "viewer"),
    ("GET", "/api/setup", ("tz",), (), (), "admin"),
    ("GET", "/api/rf", ("hours", "source"), (), (), "viewer"),
    ("GET", "/api/audit", ("limit", "before", "about"), (), (), "admin"),
    ("GET", "/api/history", ("day", "since", "until", "tz", "type", "node", "sensor", "zone", "source", "order",
                             "limit", "cursor"), (), (), "viewer"),
    ("GET", "/api/history/choices", ("day", "since", "until", "tz", "coverage"), (), (), "viewer"),
    ("GET", "/api/fusion/tactical", ("day", "since", "until", "tz", "node"), (), (), "admin"),
    ("GET", "/api/fusion/macro", ("day", "since", "until", "tz", "node", "group", "category"), (), (), "admin"),
    ("GET", "/api/fusion/macro/export", ("day", "since", "until", "tz", "node", "group", "category", "fmt"),
     (), (), "admin"),
    ("GET", "/api/range", ("since", "until", "tz"), (), (), "viewer"),
    ("GET", "/api/alerts/history", ("days",), (), (), "viewer"),
    ("POST", "/api/alerts/rules", (), RULE_KEYS, (), "operator"),
    ("PUT", "/api/alerts/rules/{rule}", (), RULE_KEYS, ("rule",), "operator"),
    ("DELETE", "/api/alerts/rules/{rule}", (), (), ("rule",), "operator"),
    ("PUT", "/api/alerts/quiet", (), ("quiet",), (), "operator"),
    ("GET", "/api/export", ("since", "until"), (), (), "admin"),
    ("GET", "/api/export", ("day", "since", "until", "tz", "type", "node", "sensor", "zone", "source", "format"),
     (), (), "admin"),
    ("GET", "/api/report", ("since", "until", "by", "source", "tz"), (), (), "viewer"),
    ("POST", "/api/login", (), ("username", "password", "code", "new_password"), (), None),
    ("POST", "/api/account/second-step/confirm", (), ("code",), (), "viewer"),
    ("POST", "/api/account/second-step", (), ("code",), (), "viewer"),  # without the password, whose failure is audited
    ("PUT", "/api/accounts/second-step-rule", (), ("rule", "code"), (), "admin"),
    ("POST", "/api/accounts/second-step-reset", (), ("name", "code"), (), "admin"),
    ("PUT", "/api/accounts/places", (), ("name", "seen", "add", "remove", "code"), (), "admin"),
    ("POST", "/api/accounts/unlimited", (), ("name", "seen", "code"), (), "admin"),
    ("POST", "/api/accounts/limited", (), ("name", "new_password", "add", "code"), (), "admin"),
    ("POST", "/api/account/password", (), ("new_password", "code"), (), "viewer"),
    ("POST", "/api/accounts", (), ("name", "role", "new_password", "code"), (), "admin"),
    ("POST", "/api/accounts/password", (), ("name", "seen", "new_password", "code"), (), "admin"),
    ("PUT", "/api/accounts/role", (), ("name", "seen", "role", "code"), (), "admin"),
    ("POST", "/api/accounts/delete", (), ("name", "seen", "code"), (), "admin"),
    ("POST", "/api/accounts/sign-out", (), ("name", "code"), (), "admin"),
    ("POST", "/api/nodes/{node}/settings/revert", (), ("seq",), ("node",), "admin"),
    ("POST", "/api/nodes/{node}/settings", (), ("adapters", "zones"), ("node",), "admin"),
    ("POST", "/api/attention/ignore", (), ("id", "hours"), (), "admin"),
    ("POST", "/api/attention/unignore", (), ("id",), (), "admin"),
    ("POST", "/api/attention/maintenance", (), ("node", "sensor", "minutes"), (), "admin"),
    ("POST", "/api/attention/maintenance/end", (), ("node", "sensor"), (), "admin"),
    ("POST", "/api/cameras/remove", (), ("node", "sensor", "at"), (), "admin"),
    ("POST", "/api/walktests", (), ("node", "sensor"), (), "admin"),
    ("POST", "/api/walktests/stop", (), ("node", "sensor"), (), "admin"),
    ("POST", "/api/countchecks", (), ("node", "sensor", "zone", "kind"), (), "admin"),
    ("POST", "/api/countchecks/{check}/taps", (), ("elapsed_ms", "taps", "undo"), ("check",), "admin"),
    ("POST", "/api/countchecks/{check}/stop", (), ("elapsed_ms", "end_ms", "taps", "undo"), ("check",), "admin"),
    ("DELETE", "/api/countchecks/{check}", (), (), ("check",), "admin"),
    ("PUT", "/api/retention", (), ("standard", "minimal", "audit", "events", "dry_run", "confirm", "expect",
                                     "as_of"), (), "admin"),
    ("POST", "/api/delete", (), ("confirm", "since", "until", "prefix", "simulated_only"), (),
     "admin"),
    ("PUT", "/api/privacy/level", (), ("level", "dry_run", "confirm", "expect", "as_of"), (), "admin"),
    ("POST", "/api/privacy/consent", (), ("node_id", "sensor_id", "days"), (), "admin"),
    ("POST", "/api/privacy/consent/clear", (), ("node_id", "sensor_id"), (), "admin"),
    ("POST", "/api/privacy/forget", (), ("since", "until", "sensor", "zone", "confirm", "expect"), (), "admin"),
]


@pytest.fixture(scope="module")
def master(tmp_path_factory):
    """A simulated database and an auth store with one signed-in session per role, copied for each test."""
    path = tmp_path_factory.mktemp("fuzz")
    db, auth = str(path / "core.db"), str(path / "auth.db")
    run_scenario(Scenario(days=2, start=START, tick_s=900, period_s=900, db_path=db)).core.close()
    store = AuthStore(auth)
    for role in ROLES:
        store.set_user(role, PW, role)
    app = create_app(db, auth, secure_cookie=False, metrics_token="m")
    cookies = {}
    for role in ROLES:
        c = TestClient(app, base_url="http://localhost")
        assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
        cookies[role] = dict(c.cookies)
    for _ in range(2):  # a new install needs two readings of the consent clock before it may set a deadline
        TestClient(app, base_url="http://localhost", cookies=cookies["admin"]).get("/api/privacy/consents")
        time.sleep(0.01)
    return path, db, auth, cookies


def table_dump(db: str) -> dict:
    con = sqlite3.connect(db)
    try:
        have = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        # the consent clock keeps its own readings of the wall clock on every consent call (privacy_surface.clock):
        # bookkeeping, not data, and a refused call may take a reading
        where = " where key not like 'consent_%'"
        out = {t: con.execute(f"select * from {t}{where if t == 'settings' else ''} order by 1, 2").fetchall()
               for t in WRITE_TABLES if t in have and t != "events"}
        return out | {"events": con.execute("select count(*) from events").fetchone()}
    finally:
        con.close()


def session(master, tmp_path):
    _, src, src_auth, cookies = master
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    shutil.copy(src, db)
    shutil.copy(src_auth, auth)
    app = create_app(db, auth, secure_cookie=False, metrics_token="m")
    clients = {role: TestClient(app, base_url="http://localhost", raise_server_exceptions=False, cookies=cookies[role])
               for role in ROLES}
    clients[None] = TestClient(app, base_url="http://localhost", raise_server_exceptions=False)
    return db, clients


def check_response(r, label: str, took: float):
    assert r.status_code < 500, f"{label}: {r.status_code} {r.text[:300]}"
    assert took < BUDGET_S, f"{label}: took {took:.1f}s"
    text = r.text if len(r.content) < 2_000_000 else ""
    for marker in ("Traceback", 'File "', "sqlite3.", "KeyError", "TypeError", "ValueError", "Exception"):
        assert marker not in text, f"{label}: {marker!r} in the body: {text[:300]}"


def fire(client, method, path, query, body, raw=None):
    t = time.monotonic()
    kw = {"headers": H}
    if raw is not None:
        kw["content"] = raw
        kw["headers"] = {**H, "content-type": "application/json"}
    elif body is not None:
        kw["content"] = json.dumps(body)  # allow_nan: NaN and Infinity do reach a server from a hostile client
        kw["headers"] = {**H, "content-type": "application/json"}
    r = client.request(method, path, params=query, **kw)
    return r, time.monotonic() - t


@pytest.mark.parametrize("route", ROUTES, ids=lambda r: f"{r[0]} {r[1]}" + (" day" if "day" in r[2] else ""))
def test_route_survives_fuzzing(master, tmp_path, route):
    method, template, qnames, bkeys, pnames, role = route
    db, clients = session(master, tmp_path)
    client = clients[role]
    rng = random.Random(f"{SEED}{method}{template}{'day' if 'day' in qnames else ''}")
    for _ in range(CALLS):
        path = template
        for p in pnames:
            seg = rng.choice(IDS + NASTY_STR[:15])
            path = path.replace("{" + p + "}", quote(seg, safe="/%" if rng.random() < 0.5 else ""))
        query = {q: query_value(rng) for q in qnames if rng.random() < 0.8}
        body = None
        raw = None
        if method != "GET":
            body = body_of(rng, bkeys)
            if rng.random() < 0.06:
                raw = rng.choice([b"{", b"", b"\xff\xfe", b'{"a":NaN}', b"[" * 5000,
                                  b'{"a":' * 500 + b"1" + b"}" * 500])
        before = table_dump(db)
        try:
            r, took = fire(client, method, path, query, body, raw)
        except Exception as exc:  # an exception that escaped the app is a 500 too
            pytest.fail(f"{method} {path} {query} {str(body)[:200]}: raised {exc!r}")
        label = f"{method} {path[:80]!r} {query!r:.200} body={json.dumps(body, default=str)[:200]}"
        check_response(r, label, took)
        if r.status_code >= 400 and template != "/api/login":
            assert table_dump(db) == before, f"{label}: {r.status_code} but the store changed"


def test_near_valid_history_queries(master, tmp_path):
    """One value wrong in an otherwise accepted query: that reaches the store, which random junk in every value does
    not. A viewer never gets an operator-only kind out of it, whatever the value."""
    db, clients = session(master, tmp_path)
    good = {"day": f"{START:%Y-%m-%d}", "tz": "Europe/Berlin", "type": "sensor.health", "node": "node-a",
            "sensor": "node-a-cam", "zone": "driveway", "source": "all", "order": "desc", "limit": "5"}
    rng = random.Random(SEED + "history")
    client, answered = clients["viewer"], 0
    for _ in range(CALLS * 8):
        q = {k: v for k, v in good.items() if k in ("day", "limit") or rng.random() < 0.3}
        name = rng.choice(list(good) + ["cursor"])
        q[name] = rng.choice(["presence.enrolled_device", "node.status", "node-a-supervisor"]) if rng.random() < 0.3 \
            else query_value(rng)
        r, took = fire(client, "GET", "/api/history", q, None)
        check_response(r, f"GET /api/history {q!r:.300}", took)
        if r.status_code == 200:
            answered += 1
            assert not any(e["event_type"].startswith(("presence.", "sensor.zones", "sensor.lines", "sensor.adapter",
                                                        "sensor.option", "node."))
                           for e in r.json()["events"]), q
    assert answered >= CALLS


def test_large_limits_are_clamped(master, tmp_path):
    db, clients = session(master, tmp_path)
    v, a = clients["viewer"], clients["admin"]
    for path in ("/api/events?limit=1001", "/api/events?limit=10000000000000000000", "/api/summary?days=401",
                 "/api/digest?hours=73", "/api/rf?hours=169", "/api/rf?hours=1e999", "/api/rf?hours=nan",
                 "/api/progress?days=100000", "/api/events?limit=0", "/api/events?limit=-5",
                 f"/api/history?day={START:%Y-%m-%d}&limit=1001"):
        assert v.get(path).status_code == 422, path
    assert a.get("/api/audit?limit=2001").status_code == 422
    assert len(v.get("/api/events?limit=1000").json()) <= 1000


def test_oversized_and_chunked_bodies_are_refused(master, tmp_path):
    db, clients = session(master, tmp_path)
    before = table_dump(db)
    r = clients["admin"].post("/api/delete", content=b"{" + b" " * 20000 + b"}",
                              headers={**H, "content-type": "application/json"})
    assert r.status_code == 413
    assert table_dump(db) == before


def test_hostile_path_ids_never_reach_a_write(master, tmp_path):
    db, clients = session(master, tmp_path)
    before = table_dump(db)
    for node in ("../x", "%2e%2e", "a/b", "A", "a" * 200, "x%00", "‮"):
        for suffix, body in (("/settings", {"adapters": {}}), ("/settings/revert", {"seq": 1})):
            r = clients["admin"].post(f"/api/nodes/{node}{suffix}", json=body, headers=H)
            assert r.status_code in (404, 405, 422), (node, r.status_code)
    assert table_dump(db) == before


# -- near-valid bodies: one thing wrong in an otherwise accepted request, which reaches the code behind validation
D0 = f"{START:%Y-%m-%d}T00:00:00Z"
D1 = f"{START + timedelta(days=1):%Y-%m-%d}T00:00:00Z"
SQUARE = [0.1, 0.1, 0.9, 0.1, 0.9, 0.9, 0.1, 0.9]
SEEDS = [
    ("POST", "/api/nodes/node-a/settings", {"adapters": {"node-a-sdr": {"enabled": False}}}),
    ("POST", "/api/nodes/node-a/settings", {"zones": {"node-a-cam": [{"name": "driveway", "polygon": SQUARE}]}}),
    ("POST", "/api/nodes/node-a/settings/revert", {"seq": 1}),
    ("POST", "/api/alerts/rules", {"kind": "activity", "type": "vision.vehicle.entered", "zone": "driveway",
                                   "days": [0, 4], "start": 1320, "end": 360, "source": "all", "cooldown": 30,
                                   "enabled": True}),
    ("POST", "/api/alerts/rules", {"kind": "system", "level": "error", "cooldown": 5, "enabled": True}),
    ("PUT", "/api/alerts/quiet", {"quiet": {"start": 1320, "end": 420}}),
    ("POST", "/api/attention/ignore", {"id": "x", "hours": 24}),
    ("POST", "/api/attention/unignore", {"id": "x"}),
    ("POST", "/api/attention/maintenance", {"node": "node-a", "sensor": "node-a-cam", "minutes": 30}),
    ("POST", "/api/attention/maintenance/end", {"node": "node-a", "sensor": "node-a-cam"}),
    ("POST", "/api/walktests", {"node": "node-a", "sensor": "node-a-cam"}),
    ("POST", "/api/walktests/stop", {"node": "node-a", "sensor": "node-a-cam"}),
    ("POST", "/api/countchecks", {"node": "node-a", "sensor": "node-a-cam", "zone": "driveway", "kind": "person"}),
    ("POST", "/api/countchecks/CHECK/taps", {"elapsed_ms": 900, "taps": [{"n": 1, "at_ms": 5}], "undo": [2]}),
    ("POST", "/api/countchecks/CHECK/stop", {"elapsed_ms": 900, "end_ms": 800, "taps": [{"n": 3, "at_ms": 7}]}),
    ("PUT", "/api/retention", {"standard": 120, "audit": 400}),
    ("PUT", "/api/retention", {"standard": 30, "dry_run": True}),
    ("PUT", "/api/retention", {"standard": 30, "audit": 400, "confirm": "retention", "expect": 0,
                                "as_of": "NOW"}),
    ("POST", "/api/delete", {"confirm": "delete", "since": D0, "until": D1, "prefix": "rf."}),
    ("PUT", "/api/privacy/level", {"level": "standard", "dry_run": True}),
    ("PUT", "/api/privacy/level", {"level": "minimal", "confirm": "level", "expect": 0,
                                    "as_of": "NOW"}),
    ("POST", "/api/privacy/consent", {"node_id": "node-a", "sensor_id": "node-a-cam", "days": 30}),
    ("POST", "/api/privacy/consent/clear", {"node_id": "node-a", "sensor_id": "node-a-cam"}),
    ("POST", "/api/privacy/forget", {"since": D0, "until": D1, "sensor": "node-a-sdr", "zone": "driveway"}),
    ("POST", "/api/privacy/forget", {"since": D0, "until": D1, "confirm": "forget", "expect": 3}),
]


def with_check(path: str, db: str, clients) -> str:
    """For a count check: the camera reports the zone, and CHECK in the path is a check that was just started."""
    if "/api/countchecks" not in path:
        return path
    when = datetime.now(timezone.utc)
    core = CoreService(db)
    # as a node reports it, the number of zones first: the lab node before it said one, so without it the report
    # would count as one that broke off, and no count check starts on zones that are not certain
    for kind, zone, meta in (("sensor.lines", None, {"zones": 1}), ("sensor.zones", "driveway", {"polygon": SQUARE})):
        e = make_event(sensor_id="node-a-cam", node_id="node-a", event_type=kind, adapter="t", synthetic=True,
                       when=when, zone=zone, metadata=meta)
        assert core.ingest(json.dumps(e.to_dict()), when) == "accepted"
    core.close()
    if "CHECK" not in path:
        return path
    r = clients["admin"].post("/api/countchecks", headers=H, json={
        "node": "node-a", "sensor": "node-a-cam", "zone": "driveway", "kind": "person"})
    assert r.status_code == 200, r.text
    return path.replace("CHECK", r.json()["id"])


def fresh(good: dict) -> dict:
    """A seed with the time of its count: read when the test runs, not at import."""
    return {**good, "as_of": format_ts(datetime.now(timezone.utc))} if "as_of" in good else good


def mutate(rng: random.Random, value):
    """Replace one random leaf or entry of a copy of `value` by junk, drop it, or add a key."""
    value = json.loads(json.dumps(value))
    if not isinstance(value, (dict, list)) or rng.random() < 0.05:
        return junk(rng)
    node = value
    while True:
        kids = list(node) if isinstance(node, dict) else list(range(len(node)))
        if not kids:
            break
        k = rng.choice(kids)
        if isinstance(node[k], (dict, list)) and node[k] and rng.random() < 0.6:
            node = node[k]
            continue
        roll = rng.random()
        if roll < 0.6:
            node[k] = junk(rng)
        elif roll < 0.8 and isinstance(node, dict):
            del node[k]
        elif isinstance(node, dict):
            node[rng.choice(NASTY_STR[:20])] = junk(rng)
        else:
            node.append(junk(rng))
        break
    return value


@pytest.mark.parametrize("seed", SEEDS, ids=lambda x: f"{x[0]} {x[1]} {sorted(x[2])}" if isinstance(x, tuple) else "")
def test_near_valid_bodies(master, tmp_path, seed):
    method, path, good = seed
    db, clients = session(master, tmp_path)
    rng = random.Random(f"{SEED}{method}{path}{sorted(good)}")
    path = with_check(path, db, clients)
    for _ in range(CALLS):
        body = mutate(rng, fresh(good))
        before = table_dump(db)
        r, took = fire(clients["admin"], method, path, {}, body)
        label = f"{method} {path} body={json.dumps(body, default=str)[:300]}"
        check_response(r, label, took)
        if r.status_code >= 400:
            assert table_dump(db) == before, f"{label}: {r.status_code} but the store changed"


def test_seeds_are_accepted_when_unmutated(master, tmp_path):
    """The seeds themselves must reach past validation, or the mutations above test nothing."""
    db, clients = session(master, tmp_path)
    ok = 0
    for method, path, good in SEEDS:
        r, _ = fire(clients["admin"], method, with_check(path, db, clients), {}, fresh(good))
        if "/api/countchecks" in path:
            assert r.status_code == 200, (path, r.text)
            clients["admin"].delete(f"/api/countchecks/{r.json().get('id') or r.url.path.split('/')[3]}", headers=H)
        assert r.status_code < 500, (path, r.text[:200])
        ok += r.status_code < 300
    assert ok >= 10


NON_FINITE = [b"NaN", b"Infinity", b"-Infinity", b"[NaN]", b"[1e999, Infinity]", b'{"a":[NaN]}', b'{"seq":NaN}']


def test_non_finite_json_is_a_422_not_a_500(master, tmp_path):
    """FastAPI echoes the rejected input in its 422 body; NaN and Infinity cannot be written as JSON."""
    db, clients = session(master, tmp_path)
    for method, template, _, _, _, role in [r for r in ROUTES if r[0] != "GET"]:
        path = template.replace("{node}", "node-a")
        for raw in NON_FINITE:
            before = table_dump(db)
            r = clients[role].request(method, path, content=raw, headers={**H, "content-type": "application/json"})
            missing = (r.status_code == 403 and "Not confirmed." in r.text  # the password, which these ask for first
                       and (method, path) in ASK_THE_PASSWORD)
            none_begun = r.status_code == 409 and path == "/api/account/second-step/confirm"
            assert missing or none_begun or r.status_code in (401, 404, 422), (
                method, path, raw, r.status_code, r.text[:200])
            assert "input" not in r.text and "Traceback" not in r.text
            if path != "/api/login":  # a failed sign-in is audited
                assert table_dump(db) == before, (method, path, raw)


@pytest.mark.parametrize("seq", [2**63, 2**63 - 1, 10**30, -2**63, 2**64])
def test_revert_with_a_number_beyond_the_store_is_refused(master, tmp_path, seq):
    """The command number went straight into a SQLite query, which cannot hold more than 63 bits: a 500."""
    db, clients = session(master, tmp_path)
    before = table_dump(db)
    r = clients["admin"].post("/api/nodes/node-a/settings/revert", json={"seq": seq}, headers=H)
    assert r.status_code in (404, 422), (seq, r.status_code, r.text[:200])
    assert table_dump(db) == before
