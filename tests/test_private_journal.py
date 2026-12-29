"""Synthetic operator actions only. No production database is opened."""
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from signalweave_api import journeys as j
from signalweave_events import format_ts

NOW = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)


@pytest.fixture
def path(tmp_path):
    file = tmp_path / "owner.db"
    j.provision(file)
    return file


def report(action="mark", at=NOW):
    return {"id": str(uuid4()), "action": action, "at": format_ts(at)}


def test_controls_are_serial_and_retryable(path):
    prev = None
    for action, state in [("start", "active"), ("pause", "paused"), ("resume", "active"), ("end", "idle")]:
        command = dict(id=str(uuid4()), action=action, revision=prev)
        with j.transaction(path, NOW) as db:
            assert j.apply(db, NOW, command) == {"saved": 1, "duplicates": 0}
            assert j.apply(db, NOW, command) == {"saved": 0, "duplicates": 1}
        with j.transaction(path, NOW) as db:
            view = j.snapshot(db, NOW)
            assert (view["state"], view["revision"]) == (state, command["id"])
            assert view["entries"][-1] == {"action": action, "at": "2026-12-29T12:00:00.000000Z", "imported": False}
            next_action = view["controls"][0]
            with pytest.raises(j.Conflict):
                j.apply(db, NOW, dict(command, action=next_action, id=str(uuid4())))
            with pytest.raises(j.Conflict):
                j.apply(db, NOW, dict(command, revision=command["id"], id=str(uuid4())))
        prev = command["id"]


def test_rollback_and_retry(path):
    item = report("travel", NOW - timedelta(hours=1))
    earlier = report("nearby", NOW - timedelta(hours=2))
    with pytest.raises(ValueError), j.transaction(path, NOW) as db:
        j.apply(db, NOW, {"reports": [item, {"other": "x"}]})
    with j.transaction(path, NOW) as db:
        assert not j.snapshot(db, NOW)["entries"]
        result = j.apply(db, NOW, {"reports": [item, earlier, item, report(at=NOW - timedelta(hours=72))]})
        assert result == dict(saved=2, duplicates=1, expired=1)
        assert j.apply(db, NOW, {"reports": [item]})["duplicates"] == 1
        view = j.snapshot(db, NOW)
        assert [e["action"] for e in view["entries"]] == ["nearby", "travel"]
        assert all(e["imported"] for e in view["entries"])
        assert view["urgency"] == "routine" and view["history_reasons"] == ["phone_reported_travel"]
        for other in (dict(item, action="nearby"), dict(item, at=format_ts(NOW))):
            with pytest.raises(j.Conflict):
                j.apply(db, NOW, {"reports": [other]})
        with pytest.raises(j.Conflict):
            j.apply(db, NOW, {"action": "mark", "id": item["id"]})


def test_cutoff_and_access(path):
    before = NOW - timedelta(hours=72)
    later = before + timedelta(microseconds=1)
    with j.transaction(path, before) as db:
        j.apply(db, before, {"action": "distress", "id": str(uuid4())})
        assert j.snapshot(db, before)["history_reasons"] == ["explicit_distress"]
        j.apply(db, later, {"action": "nearby", "id": str(uuid4())})
    with j.transaction(path, NOW) as db:
        assert db.execute("SELECT * FROM access").fetchall() == []
        view = j.snapshot(db, NOW)
        assert view["state"] == "idle" and view["revision"] is None
        assert view["entries"] == [{"action": "nearby", "at": "2026-12-26T12:00:00.000001Z", "imported": False}]
        assert view["urgency"] == "routine"
        j.snapshot(db, NOW)
        assert db.execute("SELECT reads FROM access").fetchone() == (2,)


def test_projection(path):
    item = report()
    with j.transaction(path, NOW) as db:
        for invalid in [None, {}, [], [item] * 65, ["x"], [dict(item, at=None)],
                        [dict(item, at="2026-12-29T12:00:00+00:00")], [dict(item, at="2026-12-29T12:00:00.0Z")],
                        [dict(item, action="start")], [report(at=NOW + timedelta(microseconds=1))],
                        [dict(item, ble_addr="00:11:22:33:44:55")]]:
            with pytest.raises(ValueError):
                j.apply(db, NOW, {"reports": invalid})
        for bad in (None, 42, "00000000-0000-0000-0000-000000000000", uuid4().hex, str(uuid4()).upper()):
            with pytest.raises(ValueError):
                j.apply(db, NOW, {"action": "mark", "id": bad})
        for bad in (item, {"action": "mark"}, {"action": "start", "id": str(uuid4())}, {"action": "other"}):
            with pytest.raises(ValueError):
                j.apply(db, NOW, bad)
        assert not j.snapshot(db, NOW)["entries"]
        assert j.apply(db, NOW, {"reports": [report() for _ in range(64)]})["saved"] == 64


def test_private_file_and_capacity(path, monkeypatch):
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        j.provision(path)
    link = path.with_suffix(".link")
    link.symlink_to(path)
    with pytest.raises(PermissionError):
        j.expire(link)
    path.chmod(0o640)
    with pytest.raises(PermissionError):
        j.expire(path)
    path.chmod(0o600)
    monkeypatch.setattr(j, "LIMIT", 2)
    with j.transaction(path, NOW) as db:
        key = str(uuid4())
        target = {"id": key, "action": "mark"}
        j.apply(db, NOW, target)
        assert j.apply(db, NOW, target)["duplicates"] == 1
        with pytest.raises(j.Conflict):
            j.apply(db, NOW, dict(target, id=str(uuid4())))
        assert db.execute("PRAGMA secure_delete").fetchone() == (1,)


def test_command_line(tmp_path, capsys, monkeypatch):
    path = tmp_path / "portable.db"

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["journeys", str(path), *args])
        j.main()
        return capsys.readouterr().out

    with pytest.raises(SystemExit):
        run("init", "--owner", "not-enough")
    run("init")
    with pytest.raises(SystemExit):
        run("handoff", str(tmp_path / "empty"))
    assert json.loads(run("start"))["state"] == "active"
    assert json.loads(run("pause"))["state"] == "paused"
    assert json.loads(run("mark"))["entries"][-1]["action"] == "mark"
    assert json.loads(run("show"))["state"] == "paused"
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM journal").fetchone() == (3,)
    out = tmp_path / "output"
    run("handoff", str(out))
    reports = json.loads((out / "reports-1.json").read_text())["reports"]
    assert len(reports) == 1 and reports[0]["action"] == "mark"
    assert (out / "reports-1.json").stat().st_mode & 0o777 == 0o600


def test_trip_review_and_pause_survive_history_expiry(path):
    with j.transaction(path, NOW) as db:
        j.apply(db, NOW, {"action": "distress", "id": str(uuid4())})
        later = NOW + timedelta(seconds=1)
        start, pause = str(uuid4()), str(uuid4())
        j.apply(db, later, dict(action="start", id=start, revision=None))
        view = j.snapshot(db, later)
        assert view["urgency"] == "routine" and view["history_reasons"] == ["explicit_distress"]
        j.apply(db, later, dict(action="pause", id=pause, revision=start))
        j.apply(db, later, dict(action="travel", id=str(uuid4())))
        assert j.snapshot(db, later)["urgency"] == "review"
    future = later + j.WINDOW
    with j.transaction(path, future) as db:
        view = j.snapshot(db, future)
        assert view["state"] == "paused" and view["entries"] == []
        assert view["urgency"] == "routine"
        j.apply(db, future, dict(action="distress", id=str(uuid4())))
        resume = str(uuid4())
        j.apply(db, future + timedelta(seconds=1), dict(action="resume", id=resume, revision=pause))
        assert j.snapshot(db, future + timedelta(seconds=1))["urgency"] == "urgent"
        j.apply(db, future + timedelta(seconds=2), dict(action="end", id=str(uuid4()), revision=resume))
        assert db.execute("SELECT started FROM current").fetchone() == (None,)
