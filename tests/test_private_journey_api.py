"""Use temporary synthetic accounts and journal files only."""
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api import journeys
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_events import format_ts, parse_ts

PW = "correct horse battery"
HEADERS = {"x-signalweave": "1"}
URL = "/api/journey"


def test_owner_only_and_recovery(tmp_path, monkeypatch):
    accounts, journal = tmp_path / "auth", tmp_path / "journal"
    auth = AuthStore(str(accounts))
    for name in ("owner", "other"):
        auth.set_user(name, PW, "admin")
    journeys.provision(journal, accounts, "owner")
    app = create_app(str(tmp_path / "core"), str(accounts), secure_cookie=False, journey_path=str(journal))

    def login(name, password=PW):
        client = TestClient(app, base_url="http://localhost")
        assert client.post("/api/login", json=dict(username=name, password=password), headers=HEADERS).is_success
        return client

    other = login("other")
    assert "journey" not in other.get("/api/me").json()
    assert other.get(URL).status_code == 404
    assert other.post(URL, headers=HEADERS, json={}).status_code == 404
    client = login("owner")
    assert client.get("/api/me").json()["journey"]
    assert client.get(URL).json()["entries"] == []
    command = dict(action="start", revision=None, id=str(uuid4()))
    assert client.post(URL, json=command).status_code == 403

    def send(body):
        return client.post(URL, headers=HEADERS, json=body)

    assert send(command).json()["state"] == "active"
    assert send(command).json()["duplicates"] == 1
    assert send(dict(command, id=str(uuid4()))).status_code == 409
    bad = send(dict(command, note="private note"))
    assert bad.status_code == 422 and "private note" not in bad.text
    portable, folder = tmp_path / "offline", tmp_path / "handoff"
    for args in (["init"], ["mark"], ["mark"], ["travel"], ["distress"], ["handoff", str(folder)]):
        monkeypatch.setattr(sys, "argv", ["journeys", str(portable), *args])
        journeys.main()
    batch = json.loads((folder / "reports-1.json").read_text())
    result = send(batch).json()
    assert result["urgency"] == "urgent" and result["saved"] == 4
    assert result["reasons"] == ["explicit_distress", "phone_reported_travel"]
    assert send(batch).json()["duplicates"] == 4
    assert len(client.get(URL).json()["entries"]) == 5
    day = batch["reports"][0]["at"][:10]
    for url in ("/api/events", f"/api/history?day={day}", f"/api/export?day={day}"):
        response = client.get(url)
        assert response.is_success and "distress" not in response.text and command["id"] not in response.text
    auth.set_user("owner", PW + " reset", "admin")
    assert client.get(URL).status_code == 401
    client = login("owner", PW + " reset")
    assert client.get(URL).status_code == 404
    with pytest.raises(ValueError):
        journeys.provision(journal, accounts, "other", rebind=True)
    journeys.provision(journal, accounts, "owner", rebind=True)
    assert client.get(URL).json()["urgency"] == "urgent"
    assert other.get(URL).status_code == 404


@pytest.mark.parametrize("handoff", [False, True], ids=["owner-mark", "phone-batch"])
def test_full_journal_rolls_back_and_retries_once(tmp_path, monkeypatch, handoff):
    # Exercise the difference between fixed-width journal times and canonical handoff times.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 29, 14, 0, 0, 123400, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr("signalweave_api.app.datetime", Clock)
    accounts, journal = tmp_path / "auth", tmp_path / "journal"
    AuthStore(str(accounts)).set_user("owner", PW, "admin")
    journeys.provision(journal, accounts, "owner")
    app = create_app(str(tmp_path / "core"), str(accounts), secure_cookie=False, journey_path=str(journal))

    with closing(TestClient(app, base_url="https://localhost")) as client:
        def send(command):
            return client.post(URL, headers=HEADERS, json=command)

        login = client.post("/api/login", headers=HEADERS, json={"username": "owner", "password": PW})
        assert login.is_success
        before = send({"action": "start", "id": str(uuid4()), "revision": None}).json()
        assert before["saved"] == 1 and before["state"] == "active"
        command = {"id": str(uuid4()), "action": "mark"}
        if handoff:
            at = format_ts(parse_ts(before["as_of"]))
            command = {"reports": [
                {"id": str(uuid4()), "action": "travel", "at": at},
                {**command, "at": at},
            ]}

        # Force allocation after the mark insert, including after a valid first row in a batch.
        with closing(journeys._open(journal)) as db:
            db.executescript("""
                CREATE TABLE pressure(payload BLOB);
                CREATE TRIGGER grow AFTER INSERT ON journal WHEN NEW.action='mark'
                BEGIN INSERT INTO pressure VALUES (zeroblob(1048576)); END;
            """)
        original = journeys.apply
        errors = []

        def limited(db, now, body):
            pages = db.execute("PRAGMA page_count").fetchone()[0]
            db.execute(f"PRAGMA max_page_count={pages}")
            try:
                return original(db, now, body)
            except sqlite3.Error as exc:
                errors.append(exc.sqlite_errorcode)
                raise

        with monkeypatch.context() as fault:
            fault.setattr(journeys, "apply", limited)
            failed = send(command)
        assert errors == [sqlite3.SQLITE_FULL]
        assert failed.status_code == 503
        assert failed.json() == {"detail": "Private journal unavailable."}
        after = client.get(URL).json()
        for key in ("entries", "revision", "state", "urgency", "reasons", "history_reasons"):
            assert after[key] == before[key]
        with closing(journeys._open(journal)) as db:
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert db.execute("SELECT count(*) FROM pressure").fetchone() == (0,)
            db.executescript("DROP TRIGGER grow; DROP TABLE pressure;")

        saved = send(command).json()
        retry = send(command).json()
        expected = 2 if handoff else 1
        assert (saved["saved"], saved["duplicates"]) == (expected, 0)
        if handoff:
            assert saved["reasons"] == ["phone_reported_travel"]
        assert (retry["saved"], retry["duplicates"]) == (0, expected)
        assert len(saved["entries"]) == len(before["entries"]) + expected
        assert client.get(URL).json()["entries"] == retry["entries"] == saved["entries"]
