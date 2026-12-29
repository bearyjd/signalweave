"""Use temporary synthetic accounts and journal files only."""
import json
import sys
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api import journeys
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore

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
