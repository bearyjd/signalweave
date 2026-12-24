"""Choosing what a sensor is through the API (ADR-0031): who may, the password for a real one, and what is refused."""
import json
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api import auth as auth_module
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService
from signalweave_events import make_event

PW, H = "correct horse battery", {"x-signalweave": "1"}
CAM, WX = "porch-cam", "porch-wx"
_n = [0]


@pytest.fixture
def core(tmp_path):
    c = CoreService(str(tmp_path / "core.db"))
    yield c
    c.close()


@pytest.fixture
def app(core, tmp_path):
    store = AuthStore(str(tmp_path / "auth.db"))
    for role in ("viewer", "operator", "admin"):
        store.set_user(role, PW, role)
    return create_app(str(tmp_path / "core.db"), str(tmp_path / "auth.db"), secure_cookie=False)


def client(app, role):
    c = TestClient(app, base_url="http://localhost", raise_server_exceptions=False, headers=H)
    assert c.post("/api/login", json={"username": role, "password": PW}).status_code == 200
    return c


def put(core, sensor, kind, meta, at, synthetic=True):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id="porch", event_type=kind, when=at, adapter="a", synthetic=synthetic,
                   event_id=f"optapi-{_n[0]:08d}", metadata=meta)
    assert core.ingest(json.dumps(e.to_dict()), at) == "accepted"


def report(core, cam="installed", wx="installed", at=None, fallback=None):
    """What a node with these choices sends."""
    at = at or datetime.now(timezone.utc)
    for sensor, kind, now, choices in (
            (CAM, "sim-vision", cam, {"installed": "sim-vision", "front": "camera", "back": "camera"}),
            (WX, "sim-weather", wx, {"installed": "sim-weather", "absent": None})):
        real = not str(choices[now] or "sim-").startswith("sim-")
        put(core, sensor, "sensor.adapter", {"adapter": choices[now] or kind, "version": "1", "synthetic": not real,
            "requires_hardware": real, "vision_events": sensor == CAM}, at, not real)
        put(core, sensor, "sensor.health", {"state": "ok"}, at, not real)
        for name, adapter in choices.items():
            put(core, sensor, "sensor.option", {"option": name, "adapter": adapter, "chosen": name == now,
                "synthetic": adapter != "camera", "fallback": name == fallback}, at, not real)


def push(c, **body):
    return c.post("/api/nodes/porch/settings", json=body)


def sent(core):
    return [json.loads(row[0]) for row in core.db.execute("SELECT settings FROM node_commands ORDER BY seq")]


def answer(core, seq, result="applied"):
    core.db.execute("UPDATE node_commands SET state=? WHERE seq=?", (result, seq))
    core.db.commit()


def test_a_real_sensor_needs_the_password_and_a_simulated_one_does_not(core, app):
    report(core)
    a = client(app, "admin")
    r = push(a, options={CAM: "front"})
    assert r.status_code == 403 and not sent(core)
    r = push(a, options={CAM: "front"}, password=PW)
    assert r.status_code == 200 and sent(core) == [{"options": {CAM: "front"}}]
    assert PW not in "".join(str(x) for x in core.db.iterdump())
    answer(core, r.json()["seq"])
    report(core, "front")
    assert push(a, options={CAM: "installed"}).status_code == 200
    assert push(a, options={WX: "absent"}).status_code == 200
    assert push(a, options={WX: "absent", CAM: "back"}).status_code == 403  # one real one among them is enough


def test_a_refusal_does_not_say_which_part_was_wrong_and_guesses_are_limited_with_the_login(core, app):
    report(core)
    a, body = client(app, "admin"), {"options": {CAM: "front"}}
    answers = {(r.status_code, r.text) for r in (push(a, **body), push(a, **body, password="wrong"),
                                                 push(a, **body, password=5), push(a, **body, password=""),
                                                 push(a, **body, password="x" * 300))}
    assert len(answers) == 1 and next(iter(answers))[0] == 403
    codes = [push(a, **body, password=f"guess {i}").status_code for i in range(auth_module.MAX_FAILURES + 1)]
    assert codes == [403] * (auth_module.MAX_FAILURES - 1) + [429, 429]  # one was wrong above
    assert push(a, **body, password=PW).status_code == 429 and not sent(core)
    assert a.post("/api/login", json={"username": "admin", "password": PW}).status_code == 429
    failed = [d for _, k, d in core.audit_log() if k == "auth.confirm_failed"]
    assert len(failed) == auth_module.MAX_FAILURES and set(failed[0]) == {"user", "from"}
    assert "guess" not in json.dumps(core.audit_log()) and a.get("/api/me").status_code == 200


def test_the_right_password_clears_the_count(core, app):
    report(core)
    a = client(app, "admin")
    for _ in range(3):
        assert [push(a, options={CAM: "front"}, password="wrong").status_code
                for _ in range(auth_module.MAX_FAILURES - 1)] == [403] * (auth_module.MAX_FAILURES - 1)
        assert push(a, options={CAM: "front"}, password=PW).status_code == 200


def test_the_password_of_someone_else_does_not_do(core, app, tmp_path):
    report(core)
    AuthStore(str(tmp_path / "auth.db")).set_user("operator", "another long password", "operator")
    assert push(client(app, "admin"), options={CAM: "front"}, password="another long password").status_code == 403


@pytest.mark.parametrize("options", [
    {CAM: "nosuch"}, {"porch-gps": "installed"}, {WX: "front"}, {CAM: "rtsp://ann:hunter2@10.0.0.7/x"},
    {CAM: "/dev/video0"}, {CAM: {"name": "front"}}, {CAM: "front", "porch-nosuch": "x"}, []])
def test_only_what_the_node_offers_can_be_sent(options, core, app):
    report(core)
    r = push(client(app, "admin"), options=options, password=PW)
    assert r.status_code == 422 and "hunter2" not in r.text and not sent(core)


def test_a_node_that_offers_nothing_is_not_asked(core, app):
    """An older node, or one that was installed without --offer."""
    put(core, CAM, "sensor.adapter", {"adapter": "sim-vision", "synthetic": True}, datetime.now(timezone.utc))
    a = client(app, "admin")
    assert a.get("/api/sensor-options").json() == []
    assert push(a, options={CAM: "front"}, password=PW).status_code == 422
    assert push(a, adapters={CAM: {"enabled": False}}).status_code == 200  # as ever
    assert all("absent" not in row for row in a.get("/api/adapters").json())


def test_what_a_node_does_not_call_simulated_counts_as_real(core, app):
    report(core)
    put(core, "porch-gps", "sensor.option", {"option": "odd", "adapter": "sim-gps", "synthetic": False, "chosen": True},
        datetime.now(timezone.utc))
    assert push(client(app, "admin"), options={"porch-gps": "odd"}).status_code == 403


def test_viewers_see_none_of_it_and_operators_only_look(core, app):
    report(core, "front")
    core.queue_command("porch", {"options": {CAM: "back"}}, datetime.now(timezone.utc), "admin")
    v, o = client(app, "viewer"), client(app, "operator")
    assert v.get("/api/sensor-options").status_code == 403
    day = f"{datetime.now(timezone.utc):%Y-%m-%d}"
    for path in ("/api/events?limit=1000", f"/api/history?day={day}", f"/api/history/choices?day={day}",
                 "/api/attention",
                 "/api/summary", "/api/sensors", "/api/sensors/timeline", "/api/first-run", "/api/alerts"):
        r = v.get(path)
        assert r.status_code == 200 and "sensor.option" not in r.text and "absent" not in r.text, path
        assert '"front"' not in r.text, path
    assert v.get("/api/events?type=sensor.option").json() == []
    assert o.get("/api/sensor-options").status_code == 200
    for c in (v, o):
        assert push(c, options={CAM: "installed"}, password=PW).status_code == 403
    assert len(sent(core)) == 1


def test_the_list_says_what_is_chosen_and_what_waits(core, app):
    report(core, wx="absent", fallback="front")
    a = client(app, "admin")
    cam, wx = a.get("/api/sensor-options").json()
    assert (cam["node_id"], cam["sensor_id"], cam["waiting"]) == ("porch", CAM, False)
    assert {o["option"]: (o["chosen"], o["fallback"]) for o in cam["choices"]} == {
        "installed": (True, False), "front": (False, True), "back": (False, False)}
    assert {r["sensor_id"]: r.get("absent") for r in a.get("/api/adapters").json()} == {CAM: None, WX: True}
    assert push(a, options={WX: "installed"}).status_code == 200
    assert [s["waiting"] for s in a.get("/api/sensor-options").json()] == [False, True] and wx["choices"]


def test_a_revert_goes_back_by_name_and_asks_again_for_a_real_sensor(core, app):
    report(core, "front")
    a = client(app, "admin")
    seq = push(a, options={CAM: "installed"}).json()["seq"]
    answer(core, seq)
    report(core, "installed")
    url = "/api/nodes/porch/settings/revert"
    assert a.post(url, json={"seq": seq}).status_code == 403
    assert a.post(url, json={"seq": seq, "password": "wrong"}).status_code == 403 and len(sent(core)) == 1
    back = a.post(url, json={"seq": seq, "password": PW})
    assert back.status_code == 200 and sent(core)[-1] == {"options": {CAM: "front"}}
    answer(core, back.json()["seq"])
    report(core, "front")
    assert a.post(url, json={"seq": back.json()["seq"]}).status_code == 200  # to the simulated one: no password
    assert sent(core)[-1] == {"options": {CAM: "installed"}}


def test_zones_that_were_sent_before_a_choice_are_not_reverted_after_it(core, app):
    report(core)
    zones = {"zones": {CAM: [{"name": "drive", "polygon": [[0, 0], [1, 0], [1, 1]]}]}}
    first = core.queue_command("porch", zones, datetime.now(timezone.utc), "admin", previous=zones)
    answer(core, first)
    seq = push(client(app, "admin"), options={CAM: "front"}, password=PW).json()["seq"]
    answer(core, seq)
    assert core.revert_blocker("porch", first) == "superseded" and core.revert_blocker("porch", seq) is None


def test_sign_out_everywhere_ends_every_session_of_the_account_and_no_other(core, app):
    here, there, other = client(app, "admin"), client(app, "admin"), client(app, "operator")
    assert here.post("/api/logout-everywhere").status_code == 200
    for c in (here, there):
        assert c.get("/api/me").status_code == 401
    assert other.get("/api/me").status_code == 200
    said = [d for _, k, d in core.audit_log() if k == "auth.signed_out_everywhere"]
    assert said == [{"user": "admin", "sessions": 2}]


def test_a_cookie_that_was_copied_is_ended_too(core, app):
    here = client(app, "admin")
    thief = TestClient(app, base_url="http://localhost", headers=H, cookies=dict(here.cookies))
    assert thief.get("/api/me").status_code == 200
    here.post("/api/logout-everywhere")
    assert thief.get("/api/me").status_code == 401


def test_the_end_of_a_consent_stops_a_real_sensor_that_was_chosen(core, app):
    from signalweave_core import privacy_surface as ps
    then = datetime.now(timezone.utc) - timedelta(days=31)
    report(core, "front", at=then)
    for hours in (2, 1):
        ps.consent_sweep(core, then - timedelta(hours=hours))
    ps.set_consent(core, "porch", CAM, 30, then, "admin")
    assert not sent(core)
    for hours in range(0, 31 * 24 + 1, 6):  # core's clock is only believed in steps
        ps.consent_sweep(core, then + timedelta(hours=hours))
    stops = sent(core)
    assert stops and all(s == {"adapters": {CAM: {"enabled": False}}} for s in stops)
