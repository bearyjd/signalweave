"""Synthetic journal boundaries and local account binding."""
import os
import sqlite3
import sys
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from signalweave_api import journeys as j


def test_binding_and_local_recovery(tmp_path, monkeypatch):
    users, file = tmp_path / "accounts", tmp_path / "journal"

    class Accounts:
        def _db(self):
            return sqlite3.connect(users)

        def session(self, token, db):
            assert db.in_transaction
            return ("owner", "admin") if token == "valid" else None

    accounts = Accounts()
    with accounts._db() as db:
        db.execute("CREATE TABLE users(name, salt, role)")
        db.execute("INSERT INTO users VALUES ('owner','first','admin'),('other','second','admin'),('v','v','viewer')")
    with pytest.raises(ValueError):
        j.provision(file, users, "v")
    assert not file.exists()
    j.provision(file, users, "owner")
    assert j.authorized(file, accounts, "valid", "owner") is True
    assert j.authorized(file, accounts, "expired", "owner") is False
    assert j.authorized(None, accounts, "valid", "owner") is False
    assert j.authorized(tmp_path / "missing", accounts, "valid", "owner") is False
    with accounts._db() as db:
        db.execute("UPDATE users SET salt='new' WHERE name='owner'")
    assert j.authorized(file, accounts, "valid", "owner") is False
    with pytest.raises(ValueError):
        j.provision(file, users, "other", rebind=True)
    monkeypatch.setattr(sys, "argv", ["journeys", str(file), "rebind", "--auth", str(users), "--owner", "owner"])
    j.main()
    assert j.authorized(file, accounts, "valid", "owner") is True


def test_file_modes_without_umask_and_lock(tmp_path, monkeypatch):
    file, out = tmp_path / "db", tmp_path / "private"
    old = os.umask(0)
    try:
        j.provision(file)
        assert file.stat().st_mode & 0o777 == 0o600
        now = datetime.now(timezone.utc)
        with j.transaction(file, now) as db:
            assert db.execute("PRAGMA busy_timeout").fetchone() == (2000,)
            assert j.LIMIT == 4096
            j.apply(db, now, dict(action="mark", id=str(uuid4())))
        monkeypatch.setattr(sys, "argv", ["journeys", str(file), "handoff", str(out)])
        j.main()
        assert out.stat().st_mode & 0o777 == 0o700
        assert (out / "reports-1.json").stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(old)


def test_module_entry_and_cleanup_lock(tmp_path, monkeypatch):
    import runpy

    file = tmp_path / "cli"
    monkeypatch.setattr(sys, "argv", ["journeys", str(file), "init"])
    runpy.run_path(j.__file__, run_name="__main__")
    assert file.exists()
    statements = []
    original = j._open

    def observe(path):
        db = original(path)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(j, "_open", observe)
    j.expire(file)
    assert "BEGIN IMMEDIATE" in statements
    assert statements.index("BEGIN IMMEDIATE") < next(i for i, sql in enumerate(statements) if sql.startswith("DELETE"))


def test_import_reserves_space_for_owner_and_end(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    file = tmp_path / "temp"
    j.provision(file)
    assert j.RESERVE == 128
    monkeypatch.setattr(j, "LIMIT", 5)
    monkeypatch.setattr(j, "RESERVE", 3)
    with j.transaction(file, now) as db:
        key = str(uuid4())
        j.apply(db, now, dict(action="start", revision=None, id=key))
        j.apply(db, now, dict(action="nearby", id=str(uuid4())))
        with pytest.raises(j.Conflict):
            j.apply(db, now, dict(action="nearby", id=str(uuid4())))
        with pytest.raises(j.Conflict):
            j.apply(db, now, dict(reports=[dict(id=str(uuid4()), at=j.format_ts(now), action="distress")]))
        for action in ("mark", "distress"):
            j.apply(db, now, dict(action=action, id=str(uuid4())))
        with pytest.raises(j.Conflict):
            j.apply(db, now, dict(action="mark", id=str(uuid4())))
        j.apply(db, now, dict(action="end", revision=key, id=str(uuid4())))
        assert j.snapshot(db, now)["state"] == "idle"
