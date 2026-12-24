"""Choosing what a sensor is through the API (ADR-0031): who may, the password for a real one, and what is refused."""
import contextlib
import json
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api import auth as auth_module
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService
from signalweave_events import format_ts, make_event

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
    assert r.status_code == 200 and sent(core) == [{"options": {CAM: "front"}, "real": [CAM]}]
    for table in ("node_commands", "audit", "settings", "events"):
        assert PW not in str([tuple(row) for row in core.db.execute(f"SELECT * FROM {table}")])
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


def test_the_page_is_told_which_sensor_the_node_switched_off_by_itself(core, app):
    now = datetime.now(timezone.utc)
    put(core, CAM, "sensor.adapter", {"adapter": "camera", "synthetic": False}, now)
    for error, expected in (("StateUnreadable", [True]), (None, [None])):
        put(core, CAM, "sensor.health", {"state": "disabled", "error": error}, now)
        assert [row.get("left_off") for row in client(app, "admin").get("/api/adapters").json()] == expected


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
    assert back.status_code == 200 and sent(core)[-1] == {"options": {CAM: "front"}, "real": [CAM]}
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


def test_zones_of_a_choice_that_the_node_left_by_itself_are_not_reverted(core, app):
    report(core, "front")
    a, zones = client(app, "admin"), {CAM: [{"name": "drive", "polygon": [[0, 0], [1, 0], [1, 1]]}]}
    seq = core.queue_command("porch", {"zones": zones}, datetime.now(timezone.utc), "admin", previous={"zones": zones})
    answer(core, seq)
    assert sent(core) == [{"zones": zones, "zones_for": {CAM: "front"}}]
    report(core, "installed", fallback="front")
    assert not a.get("/api/commands").json()[0]["revertable"]
    r = a.post("/api/nodes/porch/settings/revert", json={"seq": seq})
    assert r.status_code == 409 and "something else now" in r.text and len(sent(core)) == 1
    report(core, "front")
    assert a.post("/api/nodes/porch/settings/revert", json={"seq": seq}).status_code == 200
    assert sent(core)[-1] == {"zones": zones, "zones_for": {CAM: "front"}}
    assert push(a, zones=zones, zones_for={CAM: "front"}).status_code == 422  # the server's own word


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


# -- the reviews of 2026-12-24 ------------------------------------------------------------------------
def test_a_camera_that_its_node_calls_synthetic_needs_the_password(core, app):
    report(core)
    put(core, CAM, "sensor.option", {"option": "odd", "adapter": "camera", "synthetic": True, "chosen": False},
        datetime.now(timezone.utc) + timedelta(seconds=1))
    a = client(app, "admin")
    assert push(a, options={CAM: "odd"}).status_code == 403 and not sent(core)
    assert [o["real"] for o in a.get("/api/sensor-options").json()[0]["choices"]] == [True]


def test_the_browser_cannot_say_itself_what_is_real(core, app):
    report(core)
    assert push(client(app, "admin"), options={CAM: "front"}, real=[CAM], password=PW).status_code == 422


def test_a_choice_waits_for_the_switch_and_zones_wait_for_the_choice(core, app):
    report(core)
    a = client(app, "admin")
    off = push(a, adapters={CAM: {"enabled": False}}).json()["seq"]
    assert a.get("/api/sensor-options").json()[0]["waiting"] is True
    r = push(a, options={CAM: "front"}, password=PW)
    assert r.status_code == 409 and "waits for the node" in r.text and len(sent(core)) == 1
    answer(core, off)
    assert push(a, options={CAM: "front"}, password=PW).status_code == 200
    zones = [{"name": "drive", "polygon": [[0, 0], [1, 0], [1, 1]]}]
    assert push(a, zones={CAM: zones}).status_code == 409 and len(sent(core)) == 2


def test_a_revert_of_a_choice_waits_for_the_switch_too(core, app):
    report(core)
    a = client(app, "admin")
    seq = push(a, options={CAM: "front"}, password=PW).json()["seq"]
    answer(core, seq)
    report(core, "front")
    push(a, adapters={CAM: {"enabled": False}})
    assert a.post("/api/nodes/porch/settings/revert", json={"seq": seq}).status_code == 409


def test_a_revert_does_not_go_back_to_what_an_old_report_says(core, app):
    report(core)
    a = client(app, "admin")
    answer(core, push(a, options={CAM: "back"}, password=PW).json()["seq"])  # its list is not here yet
    seq = push(a, options={CAM: "front"}, password=PW).json()["seq"]
    answer(core, seq)
    r = a.post("/api/nodes/porch/settings/revert", json={"seq": seq})
    assert r.status_code == 409 and "not known" in r.text and len(sent(core)) == 2


@pytest.mark.parametrize("revert", [False, True])
def test_a_choice_whose_session_ended_while_the_password_was_checked_is_not_sent(revert, core, app, monkeypatch):
    report(core, "front" if revert else "installed")
    a, confirm = client(app, "admin"), AuthStore.confirm
    seq = push(a, options={CAM: "installed"}).json()["seq"] if revert else None
    if revert:
        answer(core, seq)
        report(core)

    def slow(self, name, password, ip):
        ok = confirm(self, name, password, ip)
        self.logout_everywhere(name)  # by the person, on another device
        return ok
    monkeypatch.setattr(AuthStore, "confirm", slow)
    before = len(sent(core))
    r = (a.post("/api/nodes/porch/settings/revert", json={"seq": seq, "password": PW}) if revert
         else push(a, options={CAM: "front"}, password=PW))
    assert r.status_code == 401 and len(sent(core)) == before


def test_sign_out_everywhere_ends_an_export_that_runs(core, app, monkeypatch):
    from signalweave_api import app as app_module
    now = datetime.now(timezone.utc)
    for i in range(6):
        put(core, WX, "sensor.health", {"state": "ok"}, now - timedelta(seconds=i))
    a, real = client(app, "admin"), app_module.history.batches

    def batches(c, sel, **kw):
        for n, events in enumerate(real(c, sel, 2, **kw)):
            if n == 2:
                assert a.post("/api/logout-everywhere").status_code == 200
            yield events
    monkeypatch.setattr(app_module.history, "batches", batches)
    got = b""
    with contextlib.suppress(app_module.SessionEnded):
        with a.stream("GET", "/api/export", params={"since": format_ts(now - timedelta(hours=1)),
                                                    "until": format_ts(now + timedelta(hours=1))}) as r:
            assert r.status_code == 200
            for part in r.iter_bytes():
                got += part
    ended = [d for _, k, d in core.audit_log() if k == "data.exported"]
    assert ended[-1]["complete"] is False and ended[-1]["rows"] == 4 and got.count(b"\n") <= 4


def test_sign_out_everywhere_works_while_the_store_of_the_events_is_locked(core, app, monkeypatch, caplog):
    import sqlite3

    from signalweave_api import app as app_module
    a, b = client(app, "admin"), client(app, "admin")

    def locked(*args, **kw):
        raise sqlite3.OperationalError("database is locked")
    with monkeypatch.context() as m:
        m.setattr(app_module, "CoreService", locked)
        assert a.post("/api/logout-everywhere").status_code == 200
    assert a.get("/api/me").status_code == b.get("/api/me").status_code == 401
    assert "2 sessions were ended" in caplog.text


def test_a_change_that_no_node_would_read_is_refused_and_an_off_goes_past_what_waits(core, app):
    report(core)
    a = client(app, "admin")
    points, zones = [[0.123456789, 0.12345] for _ in range(500)], {CAM: []}
    for n in range(16):
        zones[CAM].append({"name": f"z{n}", "polygon": points[n * 31:(n + 1) * 31]})
    size = lambda: len(json.dumps({"zones": zones}, separators=(",", ":")))  # noqa: E731
    for point in points:
        if size() <= 16300:
            point[1] = 0.123456789012345
    assert 16300 < size() < 16384  # as much as the API reads, and more than a node does once it is signed
    r = a.post("/api/nodes/porch/settings", content=json.dumps({"zones": zones}, separators=(",", ":")),
               headers={"Content-Type": "application/json"})
    assert r.status_code == 422 and "too large" in r.json()["detail"] and sent(core) == []
    for _ in range(5):
        assert push(a, adapters={CAM: {"enabled": True}}).status_code == 200
    assert push(a, adapters={CAM: {"enabled": True}}).status_code == 429
    assert push(a, adapters={CAM: {"enabled": False}}).status_code == 200
    rows = a.get("/api/commands").json()
    assert [c["result"] for c in rows] == ["no_answer"] + ["replaced"] * 5
    assert "switch-off" in rows[1]["result_text"] and not rows[0]["revertable"]
