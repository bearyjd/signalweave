"""What core and the API do with the requests to the helper on the server (ADR-0043): what is written, what is refused,
and that a report in another form is none."""
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "scripts")]
import server_helper as sh  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from signalweave_api.app import create_app  # noqa: E402
from signalweave_api.auth import AuthStore  # noqa: E402
from signalweave_core import CoreService  # noqa: E402
from signalweave_core.serverhelper import NotNow, ServerHelper  # noqa: E402

HEADER, PW = {"x-signalweave": "1"}, "correct horse battery"
ONE, TWO = "1" * 32, "2" * 32
NOW = datetime(2026, 1, 6, 12, tzinfo=timezone.utc)
REPORT = {"v": 1, "at": "2026-01-06T12:00:00Z", "project": "signalweave", "person": False, "open": None,
          "doing": None,
          "offer": {"id": ONE, "version": "1.2-ab", "why": None},
          "back": {"id": TWO, "version": "1.1", "until": "2026-01-10T00:00:00Z", "why": None},
          "free_from": {"backup": None, "change": None}, "backups": 1, "most": 8, "last": None}


def helper_possible(core):
    return core.storage.name == "sqlite"


def nothing(core):
    return {"possible": helper_possible(core), "runs": False, "helper": None, "request": None}


def tell(core, now=None, **change):
    with core.db:
        core.db.execute(core.storage.upsert_setting_sql, ("server_helper", json.dumps(
            REPORT | ({"at": now.strftime(sh.STAMP)} if now else {}) | change)))


@pytest.fixture
def core(tmp_path):
    c = CoreService(str(tmp_path / "core.db"))
    yield c
    c.close()


def test_a_request_is_written_with_its_record(core):
    tell(core)
    helper = ServerHelper(core)
    ident = helper.ask("upgrade", ONE, NOW, "ann")
    raw = helper._raw("server_request")
    assert sh.request_in(raw, NOW) == {"id": ident, "action": "upgrade", "target": ONE}
    assert "ann" not in raw  # the helper has no use for it
    (record,) = [d for _, k, d in core.audit_log() if k == "server.request"]
    assert record == {"request": ident, "action": "upgrade", "actor": "ann", "version": "1.2-ab"}
    assert helper.view(NOW)["request"]["state"] == "waiting"
    with pytest.raises(NotNow, match="already"):
        helper.ask("backup", "", NOW, "ann")
    tell(core, doing={"id": ident, "action": "upgrade"})
    assert helper.view(NOW)["request"]["state"] == "taken"
    tell(core, last={"id": ident, "action": "upgrade", "result": "done", "reason": None,
                     "at": REPORT["at"], "lost": False})
    assert helper.view(NOW)["request"]["state"] == "answered"
    assert helper.ask("back", TWO, NOW, "ann") != ident


@pytest.mark.parametrize("change, action, target", [
    ({"at": "2026-01-06T11:57:00Z"}, "backup", ""), ({"at": "2026-01-06T12:03:00Z"}, "backup", ""),
    ({"person": True}, "backup", ""), ({"doing": {"id": ONE, "action": "backup"}}, "backup", ""),
    ({"free_from": {"backup": "2026-01-06T12:00:01Z", "change": None}}, "backup", ""),
    ({"free_from": {"change": "2026-01-06T12:00:01Z", "backup": None}}, "upgrade", ONE),
    ({"free_from": {"change": "2026-01-06T12:00:01Z", "backup": None}}, "back", TWO), ({"offer": None}, "upgrade", ONE),
    ({"offer": REPORT["offer"] | {"why": "changed"}}, "upgrade", ONE), ({"back": None}, "back", TWO),
    ({"back": REPORT["back"] | {"why": "changed"}}, "back", TWO), ({"backups": 8}, "backup", ""),
    ({}, "upgrade", TWO), ({}, "back", ONE), ({}, "backup", ONE)])
def test_what_is_known_to_be_refused_is_not_written(core, change, action, target):
    tell(core, **change)
    with pytest.raises(NotNow):
        ServerHelper(core).ask(action, target, NOW, "ann")
    assert ServerHelper(core).request() is None and not core.audit_log()


def test_the_other_kind_is_still_possible(core):
    tell(core, free_from={"backup": "2026-01-06T13:00:00Z", "change": None})
    ServerHelper(core).refuse("upgrade", ONE, NOW)
    tell(core, free_from={"change": "2026-01-06T13:00:00Z", "backup": "2026-01-06T12:00:00Z"})
    ServerHelper(core).refuse("backup", "", NOW)


def test_a_request_that_nobody_took_up_ends(core):
    tell(core)
    helper = ServerHelper(core)
    first = helper.ask("backup", "", NOW, "ann")
    later = NOW + timedelta(minutes=10)
    assert helper.view(later - timedelta(seconds=1))["request"]["state"] == "waiting"
    assert helper.view(later)["request"]["state"] == "expired"
    assert helper.view(NOW - timedelta(minutes=1))["request"]["state"] == "waiting"
    assert helper.view(NOW - timedelta(seconds=61))["request"]["state"] == "expired"  # the clock went back
    tell(core, later)
    assert helper.ask("backup", "", later, "ann") != first


@pytest.mark.parametrize("change", [
    {"v": 2}, {"at": "x"}, {"at": None}, {"project": "<b>"}, {"offer": {"id": "x", "version": "1", "why": None}},
    {"offer": {"id": ONE, "version": "<img>", "why": None}}, {"offer": {"id": ONE, "version": "1", "why": "because"}},
    {"offer": []}, {"doing": {"id": ONE, "action": "rm"}}, {"back": REPORT["back"] | {"until": "never"}},
    {"backups": -1}, {"backups": True}, {"most": "8"}, {"last": {"id": ONE}}, {"free_from": {}}, {"free_from": None},
    {"last": {"id": ONE, "action": "backup", "result": "x", "reason": None, "at": REPORT["at"], "lost": False}},
    {"open": "x"}, {"open": ["backup"]}])
def test_a_report_in_another_form_is_none(core, change):
    tell(core, **change)
    assert ServerHelper(core).view(NOW) == nothing(core)
    with pytest.raises(NotNow):
        ServerHelper(core).ask("backup", "", NOW, "ann")


@pytest.mark.parametrize("number, fine", [(0, True), (9999, True), (10_000, False), (-1, False), (1.0, False)])
def test_a_number_of_backups_has_its_bounds(core, number, fine):
    tell(core, backups=number)
    assert bool(ServerHelper(core).helper()) == fine


@pytest.mark.sqlite_only(reason="looks at the lock of the file")
def test_nobody_writes_between_the_look_and_the_request(core, tmp_path, monkeypatch):
    tell(core)
    helper, looks = ServerHelper(core), []

    def shut(*_):
        with closing(sqlite3.connect(tmp_path / "core.db", timeout=0)) as other, pytest.raises(
                sqlite3.OperationalError, match="locked"):
            other.execute("BEGIN IMMEDIATE")
        looks.append(1)
    refuse = helper.refuse
    monkeypatch.setattr(helper, "refuse", lambda *a: (shut(), refuse(*a)))
    helper.ask("backup", "", NOW, "ann", shut)
    assert len(looks) == 2


def test_only_what_is_known_is_passed_on(core):
    tell(core, secret="x", offer=REPORT["offer"] | {"path": "/home/x"})
    assert ServerHelper(core).helper() == {k: v for k, v in REPORT.items() if k != "v"}
    for raw in ("[" * 100_000, "3", "", "{"):
        with core.db:
            core.db.execute(core.storage.upsert_setting_sql, ("server_helper", raw))
            core.db.execute(core.storage.upsert_setting_sql, ("server_request", raw))
        assert ServerHelper(core).view(NOW) == nothing(core)


@pytest.mark.parametrize("lost, shown", [(True, True), (False, False), (None, False), ("yes", False)])
def test_that_something_was_lost_is_passed_on(core, lost, shown):
    tell(core, last={"id": ONE, "action": "upgrade", "result": "went_back", "reason": "interrupted",
                     "at": REPORT["at"], "lost": lost})
    assert ServerHelper(core).helper()["last"]["lost"] is shown


@pytest.mark.sqlite_only(reason="PostgreSQL takes no text that is not UTF-8")
def test_text_that_is_not_utf_8_does_not_stop_the_page(core):
    with core.db:
        core.db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('server_helper', CAST(X'ff7b' AS TEXT))")
    assert ServerHelper(core).view(NOW) == nothing(core)


def test_with_postgresql_there_can_be_no_helper(core):
    """The page told to install one, which its script refuses there."""
    assert ServerHelper(core).view(NOW)["possible"] == helper_possible(core)


@pytest.fixture
def app(tmp_path):
    AuthStore(str(tmp_path / "auth.db")).set_user("ann", PW, "admin")
    CoreService(str(tmp_path / "core.db")).close()
    return create_app(str(tmp_path / "core.db"), str(tmp_path / "auth.db"), secure_cookie=False)


def signed_in(app):
    c = TestClient(app, base_url="http://localhost")
    assert c.post("/api/login", json={"username": "ann", "password": PW}, headers=HEADER).status_code == 200
    return c


def test_the_routes(app, tmp_path):
    c = signed_in(app)
    got = c.get("/api/server").json()
    assert got["runs"] is False and got["helper"] is None and got["version"]
    body = {"action": "upgrade", "target": ONE, "password": PW}

    def post(**change):
        return c.post("/api/server/requests", json=body | change, headers=HEADER)
    assert post().status_code == 409  # no helper
    with closing(CoreService(str(tmp_path / "core.db"))) as core:
        tell(core, datetime.now(timezone.utc))
        assert post(password="wrong").status_code == 403 and post(password=None).status_code == 403
        assert post(target=TWO).status_code == 409 and post(action="restore").status_code == 422
        assert post(target=3).status_code == 422 and post(more=1).status_code == 422
        assert post(action=["backup"]).status_code == 422 and post(action={"a": 1}).status_code == 422
        kinds = [k for _, k, _ in core.audit_log()]
        assert kinds.count("auth.confirm_failed") == 1 and "server.request" not in kinds
        done = post()
        assert done.status_code == 200 and set(done.json()) == {"id"}
        assert PW not in json.dumps(core.audit_log()) + ServerHelper(core)._raw("server_request")
    assert c.get("/api/server").json()["request"] == {
        "id": done.json()["id"], "action": "upgrade", "asked": c.get("/api/server").json()["request"]["asked"],
        "state": "waiting"}
    assert post().status_code == 409


def test_a_session_that_ended_meanwhile_asks_for_nothing(app, tmp_path, monkeypatch):
    c = signed_in(app)
    with closing(CoreService(str(tmp_path / "core.db"))) as core:
        tell(core, datetime.now(timezone.utc))
        monkeypatch.setattr(AuthStore, "confirm", lambda self, name, password, ip: self.logout_everywhere(name) or True)
        got = c.post("/api/server/requests", json={"action": "backup", "target": "", "password": PW}, headers=HEADER)
        assert got.status_code == 401 and ServerHelper(core).request() is None


def test_an_account_with_a_second_step_has_to_give_a_code(app, tmp_path, monkeypatch):
    from signalweave_api.secondstep import SecondStep
    c = signed_in(app)
    with closing(CoreService(str(tmp_path / "core.db"))) as core:
        tell(core, datetime.now(timezone.utc))
        monkeypatch.setattr(SecondStep, "state", lambda self, name: "on")
        got = c.post("/api/server/requests", json={"action": "backup", "target": "", "password": PW}, headers=HEADER)
        assert got.status_code == 403 and got.json()["need"] == "code" and ServerHelper(core).request() is None


def test_every_answer_names_the_page_that_is_handed_out_now(app):
    """An open page of the version before has to say so, for every role and also after signing in again."""
    c = TestClient(app, base_url="http://localhost")
    page = c.get("/")
    mark = page.headers["x-signalweave-page"]
    assert f'<meta name="signalweave-page" content="{mark}">' in page.text and len(mark) == 16
    assert c.get("/api/events").headers["x-signalweave-page"] == mark
