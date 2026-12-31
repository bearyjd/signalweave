"""Durable guard: every route of the API has a declared minimum role, and the role is enforced.

A route that is not in ROUTES fails the test, so a new route cannot ship without a role decision. The roles follow
docs/DEPLOYMENT.md: viewer (any signed-in account), operator (sees who is home and the sensor layout, node and
privacy settings), admin (changes, exports, deletes, audit)."""
import re
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from signalweave_api import auth as auth_module
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_api.places import Limits
from signalweave_sim import Scenario, run_scenario
from starlette.routing import Mount

PW = "correct horse battery"
H = {"x-signalweave": "1"}
ROLE_NAMES = ("anonymous", "viewer", "operator", "admin")
START = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=2)
RANGE = f"since={START:%Y-%m-%d}T00:00:00Z&until={START + timedelta(days=1):%Y-%m-%d}T00:00:00Z"

# (method, path pattern) -> minimum role, or "public" (no session needed at all).
ROUTES: dict[tuple[str, str], str] = {
    ("GET", "/"): "public",
    ("GET", "/api/health"): "public",
    ("GET", "/metrics"): "public",  # its own bearer token; 404 without it (tested below)
    ("POST", "/api/login"): "public",  # needs the header, not a session (tested below)
    ("POST", "/api/logout"): "viewer",
    ("POST", "/api/logout-everywhere"): "viewer",  # ends only the sessions of the account that asks
    ("GET", "/api/me"): "viewer",
    ("GET", "/api/journey"): "admin",  # additionally pinned to one account
    ("POST", "/api/journey"): "admin",
    ("GET", "/api/events"): "viewer",
    ("GET", "/api/history"): "viewer",  # what only operators may see is left out (tests/test_event_history.py)
    ("GET", "/api/history/choices"): "viewer",
    ("GET", "/api/fusion/macro"): "admin",
    ("GET", "/api/fusion/macro/export"): "admin",
    ("GET", "/api/fusion/tactical"): "admin",
    ("GET", "/api/range"): "viewer",
    ("GET", "/api/alerts"): "viewer",  # what only operators may see is left out (tests/test_alert_rules.py)
    ("GET", "/api/alerts/history"): "viewer",
    ("GET", "/api/alerts/choices"): "operator",
    ("POST", "/api/alerts/rules"): "operator",
    ("PUT", "/api/alerts/rules/{rule_id}"): "operator",
    ("DELETE", "/api/alerts/rules/{rule_id}"): "operator",
    ("PUT", "/api/alerts/quiet"): "operator",
    ("GET", "/api/alerts/delivery"): "operator",
    ("PUT", "/api/alerts/delivery"): "admin",
    ("DELETE", "/api/alerts/delivery"): "admin",
    ("POST", "/api/alerts/delivery/test"): "admin",
    ("PUT", "/api/alerts/delivery/rules/{rule_id}"): "operator",
    ("GET", "/api/alerts/mail"): "operator",
    ("PUT", "/api/alerts/mail"): "admin",
    ("DELETE", "/api/alerts/mail"): "admin",
    ("POST", "/api/alerts/mail/test"): "admin",
    ("PUT", "/api/alerts/mail/rules/{rule_id}"): "operator",
    ("GET", "/api/summary"): "viewer",
    ("GET", "/api/digest"): "viewer",
    ("GET", "/api/progress"): "viewer",
    ("GET", "/api/first-run"): "viewer",
    ("GET", "/api/sensors"): "viewer",
    ("GET", "/api/presence"): "operator",
    ("GET", "/api/timeline"): "operator",
    ("GET", "/api/unrecognized"): "operator",
    ("GET", "/api/adapters"): "operator",
    ("GET", "/api/sensor-options"): "operator",
    ("GET", "/api/nodes"): "operator",
    ("GET", "/api/nodes/software"): "operator",
    ("GET", "/api/server"): "admin",
    ("POST", "/api/server/requests"): "admin",  # with the password (tests/test_server_requests.py)
    ("POST", "/api/nodes/{node}/settings/revert"): "admin",
    ("GET", "/api/pushes"): "operator",
    ("POST", "/api/nodes/{node}/settings"): "admin",
    ("GET", "/api/attention"): "viewer",
    ("GET", "/api/rf/baseline"): "operator",
    ("POST", "/api/attention/ignore"): "admin",
    ("POST", "/api/attention/unignore"): "admin",
    ("GET", "/api/attention/maintenance"): "viewer",
    ("POST", "/api/attention/maintenance"): "admin",
    ("POST", "/api/attention/maintenance/end"): "admin",
    ("GET", "/api/nodes/forgotten"): "operator",
    ("GET", "/api/nodes/{node}/diagnostic"): "operator",
    ("GET", "/api/sensors/timeline"): "viewer",
    ("POST", "/api/nodes/forget"): "admin",
    ("POST", "/api/cameras/remove"): "admin",
    ("POST", "/api/nodes/restore"): "admin",
    ("GET", "/api/commands"): "operator",
    ("GET", "/api/zones"): "operator",
    ("GET", "/api/lines"): "operator",
    ("GET", "/api/lines/cameras"): "operator",
    ("GET", "/api/zones/drawn"): "operator",
    ("GET", "/api/zones/presets"): "operator",
    ("GET", "/api/walktests"): "operator",
    ("POST", "/api/walktests"): "admin",
    ("POST", "/api/walktests/stop"): "admin",
    ("GET", "/api/countchecks"): "operator",
    ("POST", "/api/countchecks"): "admin",
    ("POST", "/api/countchecks/{check_id}/taps"): "admin",
    ("POST", "/api/countchecks/{check_id}/stop"): "admin",
    ("DELETE", "/api/countchecks/{check_id}"): "admin",
    ("GET", "/api/rf"): "viewer",
    ("GET", "/api/sweep"): "operator",
    ("GET", "/api/storage"): "operator",
    ("GET", "/api/preview"): "operator",
    ("GET", "/api/preview/detections"): "operator",
    ("GET", "/api/zones/suggestions"): "operator",
    ("GET", "/api/audit"): "admin",
    ("GET", "/api/tokens"): "admin",  # what a token itself may read: tests/test_api_tokens.py
    ("POST", "/api/tokens"): "admin",
    ("POST", "/api/tokens/{token_id}/revoke"): "admin",
    ("GET", "/api/account"): "viewer",  # the second step (tests/test_second_step.py)
    ("POST", "/api/account/second-step"): "viewer",
    ("POST", "/api/account/second-step/confirm"): "viewer",
    ("POST", "/api/account/second-step/off"): "viewer",
    ("POST", "/api/account/recovery-codes"): "viewer",
    ("GET", "/api/accounts"): "admin",
    ("PUT", "/api/accounts/second-step-rule"): "admin",
    ("POST", "/api/accounts/second-step-reset"): "admin",
    ("GET", "/api/accounts/places"): "admin",  # who sees only some places (tests/test_account_places.py)
    ("PUT", "/api/accounts/places"): "admin",
    ("POST", "/api/accounts/unlimited"): "admin",
    ("POST", "/api/accounts/limited"): "admin",
    ("POST", "/api/account/password"): "viewer",  # accounts and passwords (tests/test_accounts.py)
    ("POST", "/api/accounts"): "admin",
    ("POST", "/api/accounts/password"): "admin",
    ("PUT", "/api/accounts/role"): "admin",
    ("POST", "/api/accounts/delete"): "admin",
    ("POST", "/api/accounts/sign-out"): "admin",
    ("GET", "/api/retention"): "operator",
    ("GET", "/api/setup"): "admin",
    ("PUT", "/api/retention"): "admin",
    ("GET", "/api/export"): "admin",
    ("GET", "/api/handover"): "admin",
    ("GET", "/api/report"): "viewer",  # what only operators may see is left out (tests/test_reports.py)
    ("POST", "/api/delete"): "admin",
    ("GET", "/api/privacy"): "viewer",
    ("PUT", "/api/privacy/level"): "admin",
    ("GET", "/api/privacy/consents"): "operator",
    ("POST", "/api/privacy/consent"): "admin",
    ("POST", "/api/privacy/consent/clear"): "admin",
    ("POST", "/api/privacy/forget"): "admin",
}
# What an account that sees only the places it was given (ADR-0041) gets: "own" (about itself), "filtered" (only of
# those places; compared in tests/test_place_limits.py) or "all" (the same as everybody). Every other route refuses it.
LIMITED: dict[tuple[str, str], str] = {
    ("POST", "/api/logout"): "own", ("POST", "/api/logout-everywhere"): "own",
    ("GET", "/api/alerts"): "filtered", ("GET", "/api/alerts/history"): "filtered",
    ("GET", "/api/me"): "filtered", ("GET", "/api/account"): "own",
    ("POST", "/api/account/second-step"): "own", ("POST", "/api/account/second-step/confirm"): "own",
    ("POST", "/api/account/second-step/off"): "own", ("POST", "/api/account/recovery-codes"): "own",
    ("POST", "/api/account/password"): "own",
    ("GET", "/api/range"): "all",  # dates into times
    ("GET", "/api/history"): "filtered", ("GET", "/api/history/choices"): "filtered",
    ("GET", "/api/events"): "filtered", ("GET", "/api/summary"): "filtered", ("GET", "/api/digest"): "filtered",
    ("GET", "/api/progress"): "filtered", ("GET", "/api/first-run"): "filtered", ("GET", "/api/report"): "filtered",
}
SIGN_OUT = ("/api/logout", "/api/logout-everywhere")  # these end the session of the test that calls them
STATE_CHANGING = {k for k in ROUTES if k[0] not in ("GET", "HEAD")}
# concrete URL for each pattern; query strings only where a parameter is required
URLS = {"/api/nodes/{node}/settings/revert": "/api/nodes/node-a/settings/revert",
        "/api/nodes/{node}/settings": "/api/nodes/node-a/settings", "/api/export": f"/api/export?{RANGE}",
        **{f"/api/fusion/{k}": f"/api/fusion/{k}?{RANGE}" for k in ("macro", "macro/export", "tactical")},
        "/api/handover": f"/api/handover?{RANGE}",
        "/api/report": f"/api/report?since={START:%Y-%m-%d}&until={START + timedelta(days=1):%Y-%m-%d}",
        "/api/history": f"/api/history?{RANGE}", "/api/history/choices": f"/api/history/choices?{RANGE}",
        "/api/alerts/rules/{rule_id}": "/api/alerts/rules/0123456789abcdef",
        "/api/countchecks/{check_id}/taps": "/api/countchecks/0123456789ab/taps",
        "/api/countchecks/{check_id}/stop": "/api/countchecks/0123456789ab/stop",
        "/api/countchecks/{check_id}": "/api/countchecks/0123456789ab",
        "/api/tokens/{token_id}/revoke": "/api/tokens/01234567/revoke",
        "/api/alerts/delivery/rules/{rule_id}": "/api/alerts/delivery/rules/0123456789abcdef",
        "/api/alerts/mail/rules/{rule_id}": "/api/alerts/mail/rules/0123456789abcdef"}
# what asks for the password again: this is checked before anything else of the body
ASK_THE_PASSWORD = {("POST", "/api/account/second-step"), ("POST", "/api/account/second-step/off"),
                    ("POST", "/api/account/recovery-codes"), ("PUT", "/api/accounts/second-step-rule"),
                    ("POST", "/api/accounts/second-step-reset")}
# a body the route cannot accept, so a call that gets past the role check never changes anything
BODIES = {"/api/delete": {"confirm": "no"}, "/api/privacy/forget": {}, "/api/privacy/consent": {},
          "/api/privacy/consent/clear": {}, "/api/privacy/level": {}, "/api/retention": {"standard": 0},
          "/api/walktests": {}, "/api/walktests/stop": {}, "/api/attention/ignore": {}, "/api/tokens": {},
          "/api/tokens/{token_id}/revoke": {}, "/api/account/second-step": {}, "/api/account/second-step/confirm": {},
          "/api/account/second-step/off": {}, "/api/account/recovery-codes": {},
          "/api/accounts/second-step-rule": {}, "/api/accounts/second-step-reset": {},
          "/api/accounts/places": {}, "/api/accounts/unlimited": {}, "/api/accounts/limited": {},
          "/api/account/password": {}, "/api/accounts": {}, "/api/accounts/password": {}, "/api/accounts/role": {},
          "/api/accounts/delete": {}, "/api/accounts/sign-out": {},
          "/api/countchecks": {}, "/api/countchecks/{check_id}/taps": {}, "/api/countchecks/{check_id}/stop": {},
          "/api/attention/unignore": {}, "/api/attention/maintenance": {}, "/api/attention/maintenance/end": {},
          "/api/alerts/rules": {}, "/api/alerts/rules/{rule_id}": {}, "/api/alerts/quiet": {},
          "/api/alerts/delivery": {}, "/api/alerts/delivery/rules/{rule_id}": {}, "/api/alerts/mail": {},
          "/api/alerts/mail/rules/{rule_id}": {},
          "/api/cameras/remove": {}, "/api/nodes/forget": {}, "/api/nodes/restore": {},
          "/api/nodes/{node}/settings": {}, "/api/nodes/{node}/settings/revert": {}}
LEAKS = re.compile(r"Traceback|File \"|\.py\b|/home/|/tmp/|/data/|sqlite|Error:|node-a", re.I)


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("roles") / "core.db")
    run_scenario(Scenario(days=2, start=START, tick_s=600, period_s=600, db_path=path)).core.close()
    return path


@pytest.fixture
def env(db, tmp_path):  # accounts and the login throttle are per test: one test's lockout must not reach another
    store = AuthStore(str(tmp_path / "auth.db"))
    for role in ROLE_NAMES[1:]:
        store.set_user(role, PW, role)
    return db, str(tmp_path / "auth.db")


@pytest.fixture
def app(env):
    db, authdb = env
    return create_app(db, authdb, secure_cookie=False, metrics_token="m-token")


def client(app, role):
    c = TestClient(app, base_url="http://localhost", raise_server_exceptions=False)
    if role != "anonymous":
        assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
    return c


def call(c, method, pattern, headers=H):
    url = URLS.get(pattern, pattern)
    if method in ("GET", "HEAD"):
        return c.request(method, url, headers=headers)
    return c.request(method, url, json=BODIES.get(pattern, {}), headers=headers)


def test_every_route_is_in_the_table(app):
    found = set()
    for r in app.routes:
        if isinstance(r, APIRoute):
            found |= {(m, r.path) for m in r.methods - {"HEAD"}}
        elif isinstance(r, Mount):
            assert r.path == "/static", f"unexpected mount {r.path}: decide who may read it"
        else:
            assert getattr(r, "path", "") in ("/docs/oauth2-redirect",), f"unexpected route {r!r}"
    assert found == set(ROUTES), (f"routes without a role decision: {sorted(found - set(ROUTES))}; "
                                  f"table entries without a route: {sorted(set(ROUTES) - found)}")
    assert not any(r.path in ("/docs", "/redoc", "/openapi.json") for r in app.routes if hasattr(r, "path"))


@pytest.mark.parametrize("role", ROLE_NAMES)
def test_each_route_as_each_role(app, role):
    c = client(app, role)
    rank = {"public": 0, "viewer": 1, "operator": 2, "admin": 3}
    me = rank.get(role, 0)
    for (method, pattern), need in ROUTES.items():
        if need == "public" or pattern in SIGN_OUT:
            continue
        r = call(c, method, pattern)
        label = f"{role} {method} {pattern}"
        assert r.status_code < 500, label
        if me < rank[need]:
            assert r.status_code == (401 if role == "anonymous" else 403), (label, r.status_code, r.text[:200])
        elif r.status_code == 403 and (method, pattern) in ASK_THE_PASSWORD:  # past the role: the password is missing
            assert r.json()["detail"].startswith("Not confirmed."), (label, r.text[:200])
        else:
            assert r.status_code not in (401, 403), (label, r.status_code, r.text[:200])


def test_a_limited_account_is_refused_on_every_other_route(app, env):
    """Also with places that it was given: it is the route that decides, and a new one that says nothing refuses."""
    Limits(AuthStore(env[1])).change("viewer", [("node-a", "driveway-cam", "driveway")],
                                      shown={("node-a", "driveway-cam", "driveway")})
    c = client(app, "viewer")
    assert set(LIMITED) <= {k for k, need in ROUTES.items() if need == "viewer"}
    for (method, pattern), need in ROUTES.items():
        if need == "public" or pattern in SIGN_OUT:
            continue
        r = call(c, method, pattern)
        if (method, pattern) in LIMITED:
            assert r.status_code not in (401, 403) or r.json()["detail"].startswith("Not confirmed."), (pattern, r.text)
        else:
            why = "only the places it was given" if need == "viewer" else "requires "
            assert r.status_code == 403 and why in r.json()["detail"], (method, pattern, r.status_code, r.text[:200])


@pytest.mark.parametrize("role", ROLE_NAMES[1:])
@pytest.mark.parametrize("path", SIGN_OUT)
def test_logout_needs_a_session_and_the_header(app, path, role):
    assert client(app, "anonymous").post(path, headers=H).status_code == 401
    c = client(app, role)
    assert c.post(path).status_code == 403  # a cross-site form cannot sign people out
    assert c.get("/api/me").status_code == 200
    assert c.post(path, headers=H).status_code == 200
    assert c.get("/api/me").status_code == 401


def test_state_changing_routes_need_the_anti_forgery_header(app):
    c = client(app, "admin")
    for method, pattern in sorted(STATE_CHANGING):
        r = call(c, method, pattern, headers={})
        assert r.status_code == 403 and "X-SignalWeave" in r.text, (method, pattern, r.status_code, r.text[:200])
    # the header must be exactly "1"
    assert call(c, "PUT", "/api/retention", headers={"x-signalweave": "0"}).status_code == 403
    # a wrong role is told so before anything else, even with the header missing: no information either way
    v = client(app, "viewer")
    assert call(v, "POST", "/api/delete", headers={}).status_code == 403


def test_login_needs_the_header_and_is_rate_limited(app):
    c = client(app, "anonymous")
    assert c.post("/api/login", json={"username": "admin", "password": PW}).status_code == 403
    assert c.post("/api/login", json={"username": "admin", "password": PW}, headers=H).status_code == 200
    codes = [c.post("/api/login", json={"username": "ghost", "password": "x"}, headers=H).status_code
             for _ in range(auth_module.MAX_FAILURES + 2)]
    assert codes[:auth_module.MAX_FAILURES] == [401] * auth_module.MAX_FAILURES
    assert codes[auth_module.MAX_FAILURES:] == [429, 429]
    # the correct password is refused too while locked out: guessing cannot be sped up by trying it last
    assert c.post("/api/login", json={"username": "ghost", "password": PW}, headers=H).status_code == 429
    bad = c.post("/api/login", json={"username": 5, "password": ["x"]}, headers=H)
    assert bad.status_code < 500
    assert c.post("/api/login", content=b"not json", headers={**H, "content-type": "application/json"}
                  ).status_code == 422


def test_login_failure_does_not_reveal_which_part_was_wrong(app):
    c = client(app, "anonymous")
    a = c.post("/api/login", json={"username": "ghost", "password": "x"}, headers=H)
    b = c.post("/api/login", json={"username": "admin", "password": "x"}, headers=H)
    assert (a.status_code, a.text) == (b.status_code, b.text) == (401, a.text)
    assert "set-cookie" not in a.headers


def test_metrics_needs_its_token(app):
    c = client(app, "anonymous")
    assert c.get("/metrics").status_code == 404
    assert c.get("/metrics", headers={"authorization": "Bearer nope"}).status_code == 404
    assert client(app, "admin").get("/metrics").status_code == 404  # a session is not the token
    assert c.get("/metrics", headers={"authorization": "Bearer m-token"}).status_code == 200


def test_metrics_is_closed_without_a_configured_token(env):
    db, authdb = env
    app = create_app(db, authdb, secure_cookie=False, metrics_token=None)
    c = client(app, "anonymous")
    assert c.get("/metrics").status_code == 404
    assert c.get("/metrics", headers={"authorization": "Bearer "}).status_code == 404
    assert c.get("/metrics", headers={"authorization": "Bearer None"}).status_code == 404


def test_public_routes_expose_nothing_but_the_page_and_a_flag(app):
    c = client(app, "anonymous")
    assert c.get("/api/health").json() == {"ok": True}
    assert c.get("/").status_code == 200
    for path in ("/docs", "/redoc", "/openapi.json", "/api", "/api/nope"):
        assert c.get(path).status_code == 404, path


def test_static_mount_serves_only_the_dashboard_files(app):
    c = client(app, "anonymous")
    assert c.get("/static/app.js").status_code == 200
    for path in ("/static/../app.py", "/static/%2e%2e/app.py", "/static/..%2fapp.py", "/static/nope.js",
                 "/static/%2e%2e/auth.py", "/static//etc/passwd"):
        r = c.get(path)
        assert r.status_code in (400, 404), (path, r.status_code)
        assert "import" not in r.text


def test_error_bodies_carry_no_stack_trace_path_or_event_text(app):
    probes = [("GET", "/api/events?limit=abc"), ("GET", "/api/events?limit=0"), ("GET", "/api/summary?tz=Nope/Nope"),
              ("GET", "/api/summary?days=0"), ("GET", "/api/rf?source=x"), ("GET", "/api/export?since=x&until=y"),
              ("GET", "/api/history"), ("GET", "/api/history?day=x"), ("GET", "/api/history?day=2026-01-01&cursor=x"),
              ("GET", "/api/history/choices?day=2026-02-30"), ("GET", "/api/range?since=x"),
              ("GET", "/api/export?day=2026-01-01&format=xls"),
              ("GET", "/api/export"), ("GET", "/api/nope"), ("POST", "/api/delete"), ("PUT", "/api/retention")]
    for role in ROLE_NAMES:
        c = client(app, role)
        for method, url in probes:
            r = c.request(method, url, headers=H)
            assert r.status_code < 500, (role, method, url, r.status_code)
            if r.status_code >= 400:
                assert not LEAKS.search(r.text), (role, method, url, r.text[:300])
    a = client(app, "admin")
    for method, pattern in sorted(STATE_CHANGING - {("POST", p) for p in SIGN_OUT}):
        for body in ({}, [], "x", {"node": "../../etc"}, {"confirm": "delete", "since": "x", "until": "y"}):
            r = a.request(method, URLS.get(pattern, pattern), json=body, headers=H)
            assert r.status_code < 500, (method, pattern, body, r.status_code, r.text[:300])
            if r.status_code >= 400:
                assert not LEAKS.search(r.text), (method, pattern, body, r.text[:300])


def test_unreadable_bodies_are_refused_not_crashed(app):
    a = client(app, "admin")
    for kw in ({"content": b"\xff\xfe", "headers": {**H, "content-type": "application/json"}},
               {"content": b"{", "headers": {**H, "content-type": "application/json"}},
               {"content": b"x" * 20_000, "headers": {**H, "content-type": "application/json"}}):
        r = a.post("/api/delete", **kw)
        assert r.status_code in (400, 413, 422), r.status_code
        assert not LEAKS.search(r.text)
    assert a.post("/api/delete", content=iter([b"{}"]), headers=H).status_code == 411


def test_a_viewer_never_gets_what_operators_only_may_see(app):
    v, o = client(app, "viewer"), client(app, "operator")
    for t in ("presence.enrolled_device", "sensor.zones", "sensor.lines", "sensor.adapter", "sensor.option",
              "node.command", "node.status", "node.software"):
        assert v.get(f"/api/events?type={t}&limit=50").json() == [], t
        assert v.get(f"/api/events?prefix={t.split('.')[0]}&limit=1000").status_code == 200
    for e in v.get("/api/events?limit=1000").json():
        assert not e["event_type"].startswith(("presence.", "sensor.zones", "sensor.lines", "sensor.adapter",
                                               "sensor.option", "node.command", "node.status", "node.software")), \
            e["event_type"]
        assert "lat" not in e["metadata"] and "lon" not in e["metadata"]
    day = f"day={START:%Y-%m-%d}"
    for t in ("presence.enrolled_device", "sensor.zones", "sensor.lines", "sensor.adapter", "sensor.option",
              "node.command", "node.status", "node.software"):
        got = v.get(f"/api/history?{day}&type={t}").json()
        assert (got["events"], got["total"], got["more"]) == ([], 0, False), t
    assert o.get(f"/api/history?{day}&type=sensor.adapter").json()["total"] > 0
    offered = [t["name"] for t in v.get(f"/api/history/choices?{day}").json()["types"]]
    hidden = ("presence.", "sensor.zones", "sensor.lines", "sensor.adapter", "sensor.option", "node.")
    assert offered and not any(t.startswith(hidden) for t in offered)
    kinds = {e["event_type"] for e in o.get("/api/events?limit=1000").json()}
    assert "sensor.adapter" in kinds or "sensor.zones" in kinds  # the fixture has them: the filter is not vacuous


FIELDS = ("username", "password", "node", "node_id", "sensor", "sensor_id", "camera", "zone", "name", "reason", "level",
          "prefix", "confirm", "since", "until", "key", "id", "seq", "hours", "minutes", "days", "standard")


def test_text_json_cannot_encode_is_refused_not_a_500(app):
    """A lone surrogate is legal JSON (\\ud800) but cannot be stored or hashed: that is a 4xx, never a 500."""
    a = client(app, "admin")
    j = {**H, "content-type": "application/json"}
    for (method, pattern), need in sorted(ROUTES.items()):
        if method == "GET" or pattern in SIGN_OUT:
            continue
        who = client(app, "anonymous") if need == "public" else a
        url = URLS.get(pattern, pattern)
        for field in FIELDS:
            for body in ('{"%s":"x\\ud800"}' % field, '{"\\ud800":"x"}', '{"%s":["\\ud800"]}' % field,
                         '{"%s":{"k":"\\ud800"}}' % field):
                r = who.request(method, url, content=body.encode(), headers=j)
                assert r.status_code < 500, (method, pattern, body, r.status_code)
                assert not LEAKS.search(r.text), (method, pattern, body, r.text[:200])
    # the account store was not damaged: a normal sign-in still works
    assert client(app, "viewer").get("/api/me").status_code == 200


@pytest.mark.parametrize("body", [b'{"username":"a\\ud800","password":"x"}', b'{"username":"a","password":"\\ud800"}'])
def test_login_with_an_unencodable_character_is_refused(app, body):
    r = client(app, "anonymous").post("/api/login", content=body, headers={**H, "content-type": "application/json"})
    assert r.status_code in (401, 422), r.status_code
    assert not LEAKS.search(r.text)


def test_session_cookie_flags_and_server_side_logout(env):
    db, authdb = env
    app = create_app(db, authdb, secure_cookie=True)
    c = TestClient(app, base_url="https://localhost", raise_server_exceptions=False)
    r = c.post("/api/login", json={"username": "viewer", "password": PW}, headers=H)
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie
    token = c.cookies.get("sw_session")
    assert c.post("/api/logout", headers=H).status_code == 200
    stale = TestClient(app, base_url="https://localhost", cookies={"sw_session": token})
    assert stale.get("/api/me").status_code == 401  # the old cookie is dead on the server, not only deleted


def test_demotion_and_removal_apply_at_once(app, env):
    _, authdb = env
    store = AuthStore(authdb)
    o, a = client(app, "operator"), client(app, "admin")
    assert o.get("/api/storage").status_code == 200 and a.get("/api/audit").status_code == 200
    store.set_user("operator", PW, "viewer")  # a credential change ends the sessions
    assert o.get("/api/storage").status_code == 401
    store.delete_user("admin")
    assert a.get("/api/audit").status_code == 401


def test_every_response_carries_the_security_headers(app):
    c = client(app, "anonymous")
    for method, url, kw in [("GET", "/", {}), ("GET", "/api/me", {}), ("GET", "/api/nope", {}),
                            ("GET", "/static/nope.js", {}), ("POST", "/api/login", {"json": {}, "headers": H}),
                            ("POST", "/api/login", {"content": b"x" * 20_000, "headers": H}),
                            ("GET", "/api/me", {"headers": {"host": "evil.example"}})]:
        r = c.request(method, url, **kw)
        assert r.headers.get("x-content-type-options") == "nosniff", (url, r.status_code)
        assert "default-src 'self'" in r.headers.get("content-security-policy", ""), (url, r.status_code)
        assert r.headers.get("cache-control") == "no-store", (url, r.status_code)
