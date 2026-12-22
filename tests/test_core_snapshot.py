"""Destructive checks run exclusively in disposable directories."""
import errno
import json
import os
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService, privacy_surface
from signalweave_events import make_event

pytestmark = pytest.mark.sqlite_only(reason="SQLite offline file operations")
NOW = datetime(2026, 1, 6, tzinfo=timezone.utc)
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "core_snapshot.py"
PW = "correct horse battery"


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import core_snapshot
    source = tmp_path / "source.db"
    core = CoreService(str(source), profile="lab")
    event = make_event(sensor_id="wx", node_id="node", event_type="weather.observation", adapter="test",
                       when=NOW, synthetic=True, metadata={"temp_c": 2, "raining": True})
    assert core.ingest(json.dumps(event.to_dict()), NOW) == "accepted"
    core.audit(NOW, "test", {})
    core.close()
    return core_snapshot, source, tmp_path / "backup.db"


def test_roundtrip(files, tmp_path):
    mod, source, target = files
    restored = tmp_path / "restored.db"
    original = source.read_bytes()
    summary = mod.snapshot(source, target)
    assert summary[0] == 1 and len(summary[1]) == 64
    assert mod.snapshot(target) == mod.snapshot(target, restored) == summary
    assert source.read_bytes() == original
    assert target.stat().st_mode & 0o777 == restored.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        mod.snapshot(source, target)
    core = CoreService(str(restored))
    assert core.verify_audit() and core.verify_rollups() and len(core.events()) == 1
    core.close()


@pytest.mark.parametrize("damage", ["UPDATE audit SET kind='other'", "DELETE FROM rollup_weather",
                                     "DROP TABLE presence_withdrawals", "DELETE FROM settings"])
def test_refuse_inconsistent_copy(files, damage):
    mod, source, target = files
    with closing(sqlite3.connect(source)) as db:
        db.execute(damage)
        db.commit()
    with pytest.raises(ValueError):
        mod.snapshot(source, target)
    assert not target.exists()


def test_truncation_and_sidecars(files):
    mod, source, target = files
    for path in [source, target]:
        wal = Path(str(path) + "-wal")
        wal.touch()
        with pytest.raises(ValueError):
            mod.snapshot(source, target)
        wal.unlink()
    source.write_bytes(source.read_bytes()[:100])
    with pytest.raises(sqlite3.DatabaseError):
        mod.snapshot(source, target)
    assert not target.exists()


def test_interruption_before_publish(files, monkeypatch):
    mod, source, target = files
    def fail(fd):
        raise OSError(errno.ENOSPC, "simulated full device")

    with monkeypatch.context() as patch:
        patch.setattr(mod.os, "fsync", fail)
        with pytest.raises(OSError):
            mod.snapshot(source, target)
    assert not target.exists() and not list(target.parent.glob(".sw-copy-*"))
    assert mod.snapshot(source, target)[0] == 1


def test_page_limit_rolls_back(files):
    mod, source, target = files
    before = mod.snapshot(source)
    core = CoreService(str(source))
    pages = core.db.execute("PRAGMA page_count").fetchone()[0]
    core.db.execute(f"PRAGMA max_page_count={pages}")
    with pytest.raises(sqlite3.OperationalError, match="full"):
        core.audit(NOW, "test", {"fixture": "x" * 500000})
    assert core.verify_audit() and core.verify_rollups()
    core.close()
    assert mod.snapshot(source, target) == before


@pytest.mark.parametrize("trigger", ["rollup_weather_add", "rollup_weather_remove"])
def test_refuse_missing_maintenance_trigger(files, trigger):
    mod, source, target = files
    with closing(sqlite3.connect(source)) as db:
        db.execute(f"DROP TRIGGER {trigger}")
    with pytest.raises(ValueError, match="trigger"):
        mod.snapshot(source, target)
    assert not target.exists()


def test_cannot_publish_into_database_sidecar(files):
    mod, source, target = files
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(source) + suffix)
        with pytest.raises(ValueError):
            mod.snapshot(source, sidecar)
        assert not sidecar.exists()


def run(*args):
    """The documented command, in a process of its own and without a PYTHONPATH."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True, env=env,
                          timeout=120)


# -- a run that was killed ------------------------------------------------------------------------------
def test_a_working_copy_left_by_a_killed_run_is_reported_and_kept(files):
    _, source, target = files
    code = ("import sys, os, signal; sys.path.insert(0, sys.argv[1]); import core_snapshot as s; from pathlib import "
            "Path; s.os.link = lambda *a: os.kill(os.getpid(), signal.SIGKILL); "
            "s.snapshot(Path(sys.argv[2]), Path(sys.argv[3]))")
    died = subprocess.run([sys.executable, "-c", code, str(SCRIPT.parent), str(source), str(target)], timeout=120)
    (left,) = target.parent.glob(".sw-copy-*")
    held = (left / "core.db").read_bytes()
    assert died.returncode == -signal.SIGKILL and not target.exists()
    for args in (("backup", source, target), ("verify", target)):  # said every time, until someone removes it
        done = run(*args)
        assert done.returncode == 0, done.stderr
        assert str(left) in done.stderr and "not deleted" in done.stderr
    assert (left / "core.db").read_bytes() == held
    failed = run("backup", source, target)  # also when the run itself is refused
    assert failed.returncode == 1 and str(left) in failed.stderr


def test_nothing_is_reported_when_nothing_was_left(files):
    _, source, target = files
    done = run("backup", source, target)
    assert (done.returncode, done.stderr) == (0, "") and done.stdout.startswith("1 events, audit tail ")


# -- accounts -------------------------------------------------------------------------------------------
@pytest.fixture
def accounts(files, tmp_path):
    store = AuthStore(str(tmp_path / "auth.db"))
    store.set_user("ann", PW, "admin")
    store.set_user("vic", PW + "!", "viewer")
    assert store.attempt("192.0.2.7", "vic") and store.login("ann", PW, "192.0.2.7")
    return files[0], tmp_path / "auth.db", tmp_path / "auth-copy.db"


def test_accounts_roundtrip_and_sign_in(accounts, tmp_path):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    _, source, target = accounts
    original, restored = source.read_bytes(), tmp_path / "auth-restored.db"
    for args in (("backup", source, target), ("verify", target), ("restore", target, restored)):
        done = run(*args, "--accounts")
        assert (done.returncode, done.stderr) == (0, ""), done.stderr
        assert done.stdout.startswith("2 accounts, 1 admin") and "ann" not in done.stdout
    assert source.read_bytes() == original
    assert target.stat().st_mode & 0o777 == restored.stat().st_mode & 0o777 == 0o600
    client = TestClient(create_app(str(tmp_path / "source.db"), str(restored), secure_cookie=False),
                        base_url="http://localhost")
    login = lambda name, pw: client.post("/api/login", json={"username": name, "password": pw},  # noqa: E731
                                         headers={"x-signalweave": "1"})
    assert login("ann", "not the password").status_code == 401
    assert login("ann", PW).json() == {"name": "ann", "role": "admin"} and client.get("/api/audit").status_code == 200


def test_a_copy_has_no_sessions_and_no_addresses(accounts):
    mod, source, target = accounts
    with closing(sqlite3.connect(source)) as db:
        (token,) = db.execute("SELECT token_hash FROM sessions").fetchone()
        assert db.execute("SELECT count(*) FROM failures").fetchone()[0]
    assert token.encode() in source.read_bytes()
    mod.snapshot(source, target, accounts=True)
    with closing(sqlite3.connect(target)) as db:
        assert [db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("sessions", "failures")] == [0, 0]
    assert token.encode() not in target.read_bytes() and b"192.0.2.7" not in target.read_bytes()


@pytest.mark.parametrize("damage", ["DROP TABLE failures", "DELETE FROM users", "ALTER TABLE users DROP COLUMN salt",
                                    "UPDATE users SET hash=x'00' WHERE name='vic'", "UPDATE users SET role='root'"])
def test_refuse_incomplete_accounts(accounts, damage):
    mod, source, target = accounts
    with closing(sqlite3.connect(source)) as db:
        db.execute(damage)
        db.commit()
    with pytest.raises(mod.Refused):
        mod.snapshot(source, target, accounts=True)
    assert not target.exists() and not list(target.parent.glob(".sw-copy-*"))


@pytest.mark.parametrize("cut", ["page", "truncated", "empty"])
def test_refuse_corrupted_accounts(accounts, cut):
    _, source, target = accounts
    raw = source.read_bytes()
    source.write_bytes({"page": raw[:4096] + b"\xff" * 4096 + raw[8192:], "truncated": raw[:5000], "empty": b""}[cut])
    done = run("backup", source, target, "--accounts")
    assert done.returncode == 1 and not target.exists() and "Traceback" not in done.stderr


def test_the_two_kinds_of_database_are_not_mixed_up(accounts, files):
    mod, auth, target = accounts
    for source, kind in ((auth, False), (files[1], True)):
        with pytest.raises(mod.Refused):
            mod.snapshot(source, target, accounts=kind)
    assert not target.exists()


# -- what changed after the snapshot --------------------------------------------------------------------
def weather(n: int, node="hall-node", sensor="hall-wx", **kw):
    return json.dumps(make_event(**{**dict(sensor_id=sensor, node_id=node, event_type="weather.observation",
                                           adapter="test", when=NOW + timedelta(minutes=n), synthetic=True,
                                           metadata={"temp_c": 2, "raining": False}), **kw}).to_dict())


def presence(n: int, **metadata):
    return weather(n, sensor="hall-door", event_type="presence.enrolled_device",
                   metadata={"enrollment_ref": "phone-ann", **metadata})


SECRETS = ("ann", "hall-node", "hall-wx", "hall-door", "phone-ann", "porch")


@pytest.fixture
def later(files, tmp_path):
    """A snapshot, then changes made in the original: (module, snapshot, original)."""
    mod, source, target = files
    core = CoreService(str(source), profile="lab")
    for n in range(4):
        core.ingest(weather(n), NOW + timedelta(minutes=n))
    core.ingest(presence(5, present=True), NOW + timedelta(minutes=5))
    core.delete_events(NOW, "ann", since="2025-01-01T00:00:00Z", until="2025-01-02T00:00:00Z")  # before: not listed
    core.close()
    mod.snapshot(source, target)
    core, at = CoreService(str(source), profile="lab"), NOW + timedelta(hours=1)
    assert core.delete_events(at, "ann", since="2026-01-06T00:00:00Z", until="2026-01-06T00:02:00Z",
                              prefix="weather.observation") == 3
    privacy_surface.forget(core, at + timedelta(minutes=1), "ann", expect=2, sensor="hall-wx")
    core.ingest(presence(62, withdrawn=True), at + timedelta(minutes=2))
    core.set_retention({"standard": 30}, at + timedelta(minutes=3), "ann")
    core.audit(at, "auth.login", {"user": "ann"})
    core.close()
    return mod, target, source


def test_the_report_lists_what_a_restored_core_does_not_know(later):
    mod, snap, source = later
    before = source.read_bytes()
    done = run("changes", snap, source)
    assert done.returncode == 0, done.stdout + done.stderr
    out = done.stdout.splitlines()
    assert len(out) == 5 and source.read_bytes() == before
    assert out[0].startswith("2026-01-06T01:00:00Z record ") and out[0].endswith(
        "deletion: 2026-01-06T00:00:00Z to 2026-01-06T00:02:00Z, type weather.observation, 3 events")
    assert out[1].endswith("deletion (forget): the beginning to the end, one sensor only, 2 events")
    assert out[2].endswith("consent withdrawal: one enrolled device, 1 events erased")
    assert "retention change: ephemeral 1 days, short 7 days, standard 30 days" in out[3]
    assert out[4].startswith("1 consent withdrawal notices are not in the snapshot")
    assert not any(secret in done.stdout for secret in SECRETS)


def test_the_report_works_from_a_saved_audit_answer(later, tmp_path):
    mod, snap, source = later
    core = CoreService(str(source))
    log = [list(r) for r in core.audit_log()][::-1]
    core.close()
    saved = tmp_path / "audit.json"
    saved.write_text(json.dumps({"chain_intact": True, "records": log}))
    lines, doubts = mod.changes(snap, saved)
    assert doubts == [] and [("deletion" in x, "withdrawal:" in x, "retention" in x) for x in lines[:4]] == [
        (True, False, False), (True, False, False), (False, True, False), (False, False, True)]
    assert "nothing to erase" in lines[4]
    saved.write_text(json.dumps({"chain_intact": True, "records": log[:3]}))  # asked for too few records
    assert any("not in the audit source" in d for d in mod.changes(snap, saved)[1])
    saved.write_text("[]")
    with pytest.raises(mod.Refused):
        mod.changes(snap, saved)


def test_no_change_after_the_snapshot(files):
    mod, source, target = files
    mod.snapshot(source, target)
    assert mod.changes(target, source) == ([], [])
    assert run("changes", target, source).stdout.startswith("No deletion")


def test_the_report_reads_the_journal_of_a_core_that_was_killed(later, tmp_path):
    mod, snap, source = later
    core = CoreService(str(source), profile="lab")
    core.delete_events(NOW + timedelta(hours=3), "ann", since="2026-01-07T00:00:00Z", until="2026-01-08T00:00:00Z")
    core.audit(NOW + timedelta(hours=3), "test", {})
    crashed = tmp_path / "crashed.db"
    for suffix in ("", "-wal"):  # as on disk at this moment, before any clean close
        Path(str(crashed) + suffix).write_bytes(Path(str(source) + suffix).read_bytes())
    core.close()
    before = {p.name: p.read_bytes() for p in tmp_path.glob("crashed.db*")}
    assert len(before) == 2 and before["crashed.db-wal"]
    lines, doubts = mod.changes(snap, crashed)
    assert doubts == [] and any("2026-01-07T00:00:00Z to 2026-01-08T00:00:00Z, all types" in x for x in lines)
    assert {p.name: p.read_bytes() for p in tmp_path.glob("crashed.db*")} == before
    assert not list(tmp_path.glob(".sw-copy-*"))


def test_the_report_says_when_it_may_be_incomplete(later):
    mod, snap, source = later
    with closing(sqlite3.connect(source)) as db:
        db.execute("DELETE FROM audit WHERE kind='privacy.forgotten'")
        db.commit()
    lines, doubts = mod.changes(snap, source)
    assert len(lines) == 4 and any("chain is broken" in d for d in doubts)
    done = run("changes", snap, source)
    assert done.returncode == 1 and "INCOMPLETE: the audit chain is broken" in done.stdout
    with closing(sqlite3.connect(source)) as db:
        db.execute("DELETE FROM audit WHERE id<=(SELECT id FROM audit WHERE kind='data.deleted' LIMIT 1)")
        db.commit()
    lines, doubts = mod.changes(snap, source)  # the record to start from is gone: by time instead
    assert len(lines) == 4 and any("not in the audit source" in d for d in doubts)


def test_the_report_reads_around_a_damaged_audit_page(later):
    mod, snap, source = later
    core = CoreService(str(source), profile="lab")
    for n in range(200):  # so that the audit table has many pages
        core.audit(NOW + timedelta(hours=2, minutes=n), "test", {"fill": "x" * 400})
    core.delete_events(NOW + timedelta(hours=9), "ann", since="2026-01-07T00:00:00Z", until="2026-01-08T00:00:00Z")
    pages = core.db.execute("PRAGMA page_size").fetchone()[0]
    core.close()
    raw = bytearray(source.read_bytes())
    hits = [n for n in range(0, len(raw), pages) if raw[n:n + pages].count(b"x" * 400) >= 3]
    assert len(hits) > 10
    raw[hits[5]:hits[5] + pages] = b"\xff" * pages
    source.write_bytes(raw)
    lines, doubts = mod.changes(snap, source)
    assert sum("deletion" in x for x in lines) == 3  # both ends of the table
    assert "part of the audit table cannot be read" in doubts


def test_a_retention_sweep_is_counted_and_damaged_values_are_not_echoed(later):
    mod, snap, source = later
    core = CoreService(str(source), profile="lab")
    core.apply_retention(NOW + timedelta(days=60))
    core.audit(NOW, "data.deleted", {"since": "ann", "until": "x", "removed": 1})
    core.audit(NOW, "data.deleted", {"since": None, "until": None, "prefix": "ann", "removed": "ann"})
    core.close()
    lines, doubts = mod.changes(snap, source)
    assert any(x.startswith("1 retention sweeps removed") for x in lines) and doubts == ["a record cannot be read"]
    assert any("types with one prefix, an unreadable number of events" in x for x in lines)
    assert not any(secret in "\n".join(lines) for secret in SECRETS)
