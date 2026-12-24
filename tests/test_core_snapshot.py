"""Destructive checks run exclusively in disposable directories."""
import errno
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService, cameras, privacy_surface
from signalweave_core.coverage import Scope, coverage
from signalweave_events import format_ts, make_event, parse_ts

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


@pytest.mark.parametrize("tool, journal", [("snapshot", False), ("recover", False), ("recover", True)])
def test_a_copy_has_no_single_taps_of_a_count_check(files, tool, journal):
    """`recover` makes the regular backups (scripts/server_upkeep.py). The taps may not be kept for a day, and a copy
    may be. The results are kept."""
    mod, source, target = files
    done = {"id": "aa", "passes": 3, "hits": 3}
    open_ = {"id": "bb", "contact": "2026-12-24T00:00:00Z", "taps": {"1": 654321, "2": None}}
    with closing(sqlite3.connect(source)) as db:
        db.execute("INSERT INTO settings VALUES ('countchecks', ?)", (json.dumps([done, open_]),))
        db.commit()
    assert b"654321" in source.read_bytes()
    if journal:
        core = CoreService(str(source), profile="lab")  # it is stopped only after the copy, as a killed one
        core.db.execute("UPDATE settings SET value=? WHERE key='countchecks'",
                        (json.dumps([done, {**open_, "taps": {"1": 654321, "3": 765432}}]),))
        core.db.commit()
        mod.recover(source, target)
        core.close()
    elif tool == "recover":
        mod.recover(source, target)
    else:
        mod.snapshot(source, target)
    assert b"765432" not in target.read_bytes()
    with closing(sqlite3.connect(target)) as db:
        assert json.loads(db.execute("SELECT value FROM settings WHERE key='countchecks'").fetchone()[0]) == [done]
    assert b"654321" not in target.read_bytes() and b"654321" in source.read_bytes()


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
def kill_run(source, target, act):
    """Kill a run in a process of its own, with its working copy on the disk."""
    code = ("import sys, os, signal; sys.path.insert(0, sys.argv[1]); import core_snapshot as s; "
            "s.drop_tallies = lambda *a: os.kill(os.getpid(), signal.SIGKILL); "
            f"from pathlib import Path; s.{act}(Path(sys.argv[2]), Path(sys.argv[3]))")
    return subprocess.run([sys.executable, "-c", code, str(SCRIPT.parent), str(source), str(target)],
                          timeout=120).returncode


def aged(left):
    os.utime(left, (time.time() - 60,) * 2)


@pytest.mark.parametrize("act", ["snapshot", "recover"])
def test_a_working_copy_left_by_a_killed_run_goes_with_the_next_run(files, act):
    """It holds all of the data, also single taps of a count check (ADR-0030), which may not be kept for a day."""
    _, source, target = files
    with closing(sqlite3.connect(source)) as db:
        db.execute("INSERT INTO settings VALUES ('countchecks', ?)", ('[{"taps": {"1": 765432}}]',))
        db.commit()
    assert kill_run(source, target, act) == -signal.SIGKILL and not target.exists()
    (left,) = target.parent.glob(".sw-copy-*")
    assert b"765432" in (left / "core.db").read_bytes(), "nothing was left: this test shows nothing"
    aged(left)
    done = run("verify", source)  # any run that looks in this place
    assert (done.returncode, done.stderr) == (0, "") and not left.exists()


def test_a_run_that_is_told_to_stop_takes_its_working_copy_along(files):
    _, source, target = files
    code = ("import os, runpy, signal, sys; os.link = lambda *a: os.kill(os.getpid(), signal.SIGTERM); "
            "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')")
    done = subprocess.run([sys.executable, "-c", code, str(SCRIPT), "backup", str(source), str(target)], timeout=120)
    assert done.returncode == 1 and not target.exists() and not list(target.parent.glob(".sw-copy-*"))


def test_a_working_copy_that_another_run_uses_stays_and_is_named(files):
    mod, source, target = files
    with mod.staging(target.parent) as used:
        (used / "core.db").write_bytes(b"x")
        aged(used)
        done = run("backup", source, target)
        assert done.returncode == 0 and str(used) in done.stderr and "still there" in done.stderr
        assert (used / "core.db").exists()
        failed = run("backup", source, target)  # also when the run itself is refused
        assert failed.returncode == 1 and str(used) in failed.stderr


def test_one_that_was_just_made_stays_because_its_run_may_not_have_the_lock_yet(files, tmp_path):
    mod, left, link = files[0], tmp_path / ".sw-copy-a", tmp_path / ".sw-copy-b"
    left.mkdir()
    link.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    assert mod.leftovers(tmp_path) == [left, link]
    aged(left)
    assert mod.leftovers(tmp_path) == [link]


@pytest.mark.parametrize("text", ["{", "null", "7", '[null, "taps", 7]', '{"taps": {"1": 765432}}'])
def test_checks_that_cannot_be_read_do_not_stop_a_copy(files, text):
    mod, source, target = files
    core = CoreService(str(source), profile="lab")
    with core.db:
        core.db.execute(core.storage.upsert_setting_sql, ("countchecks", text))
    core.close()
    mod.snapshot(source, target)
    assert b"765432" not in target.read_bytes()
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("SELECT value FROM settings WHERE key='countchecks'").fetchone() == ("[]",)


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
    assert len(out) == 6 and source.read_bytes() == before
    assert out[0].startswith("2026-01-06T01:00:00Z record ") and out[0].endswith(
        "deletion: 2026-01-06T00:00:00Z to 2026-01-06T00:02:00Z, type weather.observation, 3 events")
    assert out[1].endswith("deletion (forget): the beginning to the end, one sensor only, 2 events")
    assert out[2].endswith("consent withdrawal: one enrolled device, 1 events erased")
    assert "retention change: ephemeral 1 days, short 7 days, standard 30 days" in out[3]
    assert out[4].startswith("1 consent withdrawal notices are not in the snapshot")
    assert out[5].startswith("Note: the audit source reaches up to 2026-01-06T01:00:00Z")
    assert not any(secret in done.stdout for secret in SECRETS)


def test_the_report_works_from_a_saved_audit_answer(later, tmp_path):
    mod, snap, source = later
    core = CoreService(str(source))
    log = [list(r) for r in core.audit_log()][::-1]
    core.close()
    saved = tmp_path / "audit.json"
    saved.write_text(json.dumps({"chain_intact": True, "records": log}))
    lines, doubts, _ = mod.changes(snap, saved)
    assert doubts == [] and [("deletion" in x, "withdrawal:" in x, "retention" in x) for x in lines[:4]] == [
        (True, False, False), (True, False, False), (False, True, False), (False, False, True)]
    assert len(lines) == 4 and any("nothing to erase" in n for n in mod.changes(snap, saved)[2])
    saved.write_text(json.dumps({"chain_intact": True, "records": log[:3]}))  # asked for too few records
    assert any("not in the audit source" in d for d in mod.changes(snap, saved)[1])
    saved.write_text("[]")
    with pytest.raises(mod.Refused):
        mod.changes(snap, saved)


def test_no_change_after_the_snapshot(files):
    mod, source, target = files
    mod.snapshot(source, target)
    assert mod.changes(target, source)[:2] == ([], [])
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
    lines, doubts, _ = mod.changes(snap, crashed)
    assert doubts == [] and any("2026-01-07T00:00:00Z to 2026-01-08T00:00:00Z, all types" in x for x in lines)
    assert {p.name: p.read_bytes() for p in tmp_path.glob("crashed.db*")} == before
    assert not list(tmp_path.glob(".sw-copy-*"))


def test_the_report_says_when_it_may_be_incomplete(later):
    mod, snap, source = later
    with closing(sqlite3.connect(source)) as db:
        db.execute("DELETE FROM audit WHERE kind='privacy.forgotten'")
        db.commit()
    lines, doubts, _ = mod.changes(snap, source)
    assert len(lines) == 4 and any("chain is broken" in d for d in doubts)
    done = run("changes", snap, source)
    assert done.returncode == 1 and "INCOMPLETE: the audit chain is broken" in done.stdout
    with closing(sqlite3.connect(source)) as db:
        db.execute("DELETE FROM audit WHERE id<=(SELECT id FROM audit WHERE kind='data.deleted' LIMIT 1)")
        db.commit()
    lines, doubts, _ = mod.changes(snap, source)  # the record to start from is gone: by time instead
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
    lines, doubts, _ = mod.changes(snap, source)
    assert sum("deletion" in x for x in lines) == 3  # both ends of the table
    assert "part of the audit table cannot be read" in doubts


def test_a_retention_sweep_is_counted_and_damaged_values_are_not_echoed(later):
    mod, snap, source = later
    core = CoreService(str(source), profile="lab")
    core.apply_retention(NOW + timedelta(days=60))
    core.audit(NOW, "data.deleted", {"since": "ann", "until": "x", "removed": 1})
    core.audit(NOW, "data.deleted", {"since": None, "until": None, "prefix": "ann", "removed": "ann"})
    core.close()
    lines, doubts, _ = mod.changes(snap, source)
    assert any(x.startswith("1 retention sweeps removed") for x in lines) and doubts == ["a record cannot be read"]
    assert any("with one prefix (the audit log does not keep which), an unreadable number of events" in x
               for x in lines)
    assert not any(secret in "\n".join(lines) for secret in SECRETS)


def test_a_deletion_of_simulated_events_only_is_listed_as_that(later):
    mod, snap, source = later
    core = CoreService(str(source), profile="lab")
    since, until = "2026-01-05T00:00:00Z", "2026-01-07T00:00:00Z"
    notices = core.db.execute("SELECT * FROM presence_withdrawals").fetchall()
    n = core.delete_events(NOW + timedelta(hours=9), "ann", since=since, until=until, simulated_only=True)
    assert n and notices and core.db.execute("SELECT * FROM presence_withdrawals").fetchall() == notices
    assert core.verify_rollups()
    core.close()
    assert mod.changes(snap, source)[0][-2].endswith(
        f"deletion: {since} to {until}, all types, simulated events only, {n} events")


@pytest.mark.parametrize("kind", ["export", "database"])
def test_a_snapshot_without_audit_records_cannot_vouch_for_the_audit_source(files, tmp_path, kind):
    mod, _, _ = files
    fresh, snap = tmp_path / "fresh.db", tmp_path / "fresh-snap.db"
    CoreService(str(fresh), profile="lab").close()
    mod.snapshot(fresh, snap)
    core = CoreService(str(fresh), profile="lab")
    core.delete_events(NOW, "ann", since="2026-01-01T00:00:00Z", until="2026-01-02T00:00:00Z")
    core.set_retention({"standard": 30}, NOW, "ann")
    newest = list(core.audit_log()[-1])
    core.close()
    if kind == "export":  # cut off by its limit: the deletion is not in it
        saved = tmp_path / "audit.json"
        saved.write_text(json.dumps({"chain_intact": True, "records": [newest]}))
    else:  # another install, with nothing in it
        saved = tmp_path / "other.db"
        CoreService(str(saved), profile="lab").close()
    done = run("changes", snap, saved)
    assert done.returncode == 1 and "INCOMPLETE: the snapshot holds no audit record" in done.stdout


def test_the_report_notices_a_cut_audit_table(later):
    mod, snap, source = later
    with closing(sqlite3.connect(source)) as db:
        db.execute("DELETE FROM audit WHERE id>=(SELECT id FROM audit WHERE kind='retention.changed')")
        db.commit()
    lines, doubts, _ = mod.changes(snap, source)
    assert not any("retention" in x for x in lines) and doubts == ["the end of the audit table is missing"]


def test_an_unreadable_withdrawal_notice_is_a_doubt(later):
    _, snap, source = later
    with closing(sqlite3.connect(source)) as db:
        db.execute("UPDATE presence_withdrawals SET ts=CAST(ts AS BLOB)")
        db.commit()
    done = run("changes", snap, source, "--full")
    assert done.returncode == 1 and "INCOMPLETE: a consent withdrawal notice cannot be read" in done.stdout
    assert "retention change:" in done.stdout  # the rest is still listed


def test_the_full_report_has_what_a_deletion_must_be_repeated_with(later):
    _, snap, source = later
    core = CoreService(str(source), profile="lab")
    core.delete_events(NOW + timedelta(hours=2), "ann", since="2026-01-07T00:00:00Z", until="2026-01-08T00:00:00Z",
                       prefix="weather.")
    core.close()
    done = run("changes", snap, source, "--full")
    assert done.returncode == 0 and '"sensor": "hall-wx"' in done.stdout
    assert '{"node": "hall-node", "enrollment_ref": "phone-ann", "up_to": "2026-01-06T01:02:00.000000Z"}' in done.stdout
    assert "types with one prefix (the audit log does not keep which)" in done.stdout  # nor does the full record
    assert run("verify", snap, "--full").returncode == 2


# -- a database with its journal beside it --------------------------------------------------------------
@pytest.fixture
def killed(files, tmp_path):
    """What a killed core leaves: one event in the snapshot and the file, 30 more and the retention in the journal."""
    mod, source, snap = files
    mod.snapshot(source, snap)
    core, left = CoreService(str(source), profile="lab"), tmp_path / "left.db"
    for n in range(30):
        assert core.ingest(weather(n), NOW + timedelta(minutes=n)) == "accepted"
    core.set_retention({"standard": 30}, NOW + timedelta(hours=1), "ann")
    for suffix in ("", "-wal"):
        Path(f"{left}{suffix}").write_bytes(Path(f"{source}{suffix}").read_bytes())
    core.close()
    return mod, snap, left, Path(f"{left}-wal"), tmp_path / "recovered.db"


def test_recover_brings_the_journal_in(killed):
    mod, snap, left, wal, target = killed
    before = left.read_bytes(), wal.read_bytes()
    refused = run("backup", left, target)
    assert refused.returncode == 1 and "Do not delete it" in refused.stderr and "`recover`" in refused.stderr
    done = run("recover", left, target)
    assert (done.returncode, done.stderr) == (0, "") and done.stdout.startswith("31 events, audit tail ")
    assert (left.read_bytes(), wal.read_bytes()) == before and target.stat().st_mode & 0o777 == 0o600
    assert mod.snapshot(target)[0] == 31  # a single file that verifies
    assert mod.changes(snap, left)[1] == []
    with pytest.raises(FileExistsError):
        mod.recover(left, target)


@pytest.mark.parametrize("where", ["first page", "last page", "salt", "header", "short header", "gone, -shm left"])
def test_a_damaged_journal_is_never_a_clean_result(killed, where):
    mod, snap, left, wal, target = killed
    raw = bytearray(wal.read_bytes())
    frame = 24 + 4096
    assert (len(raw) - 32) % frame == 0
    at = {"first page": 32 + 24 + 100, "last page": len(raw) - 9, "salt": len(raw) - frame + 9, "header": 17}.get(where)
    if at:
        raw[at] ^= 1
    wal.write_bytes(raw[:20] if where == "short header" else raw)
    if where.startswith("gone"):
        wal.unlink()
        Path(f"{left}-shm").touch()
    changes = run("changes", snap, left)
    assert changes.returncode == 1 and "INCOMPLETE: " in changes.stdout and "retention change:" not in changes.stdout
    done = run("recover", left, target)
    assert done.returncode == 1 and "INCOMPLETE: " in done.stdout
    assert mod.snapshot(target)[0] < 32 and mod.recover(left, target.with_name("again.db"))[1]


FRAME = 24 + 4096


def last_transaction(wal):
    """The frames after the last but one commit in a journal."""
    raw = wal.read_bytes()
    ends = [n for n in range((len(raw) - 32) // FRAME) if raw[32 + n * FRAME + 4:32 + n * FRAME + 8] != bytes(4)]
    return raw, ends[-2] + 1, ends[-1]


@pytest.mark.parametrize("cut", [1, 16, 4096, FRAME - 10, FRAME - 4])
def test_a_cut_off_commit_is_never_a_clean_result(killed, cut):
    """The header of the last frame says that it ends a transaction, or is too short to say: maybe a confirmed one."""
    mod, snap, left, wal, target = killed
    wal.write_bytes(wal.read_bytes()[:-cut])
    for args in (("recover", left, target), ("changes", snap, left)):
        done = run(*args)
        assert done.returncode == 1 and "INCOMPLETE: the journal (-wal) or its end cannot be read" in done.stdout


@pytest.mark.parametrize("where", ["in the last frame but one", "before the last frame", "in the first frame"])
def test_a_transaction_without_its_end_is_a_doubt_when_there_is_no_index(killed, where):
    """Its commit may have been cut off with the rest, and then its events were confirmed."""
    mod, snap, left, wal, target = killed
    raw, first, last = last_transaction(wal)
    assert last > first
    wal.write_bytes(raw[:32 + {"in the last frame but one": last * FRAME - 100, "before the last frame": last * FRAME,
                               "in the first frame": first * FRAME + 100}[where]])
    for args in (("recover", left, target), ("changes", snap, left)):
        done = run(*args)
        assert done.returncode == 1 and "INCOMPLETE: the journal (-wal) or its end cannot be read" in done.stdout
        assert "Copy the -shm file along" in done.stdout


@pytest.mark.parametrize("at, value", [(4, bytes(4)), (4, b"\xff"), (0, bytes(4)), (16, b"\xff" * 8), (24, b"\xff"),
                                       (2000, b"\xff"), (8, bytes(4)), (12, bytes(4)), (24, bytes(4096))])
def test_a_damaged_last_frame_of_full_length_is_a_doubt(killed, at, value):
    """The commit field, the page number, the checksum, the page, or one of the two salts."""
    mod, snap, left, wal, target = killed
    raw = bytearray(wal.read_bytes())
    start = len(raw) - FRAME + at
    assert raw[start:start + len(value)] != value
    raw[start:start + len(value)] = value
    wal.write_bytes(raw)
    for args in (("recover", left, target), ("changes", snap, left)):
        done = run(*args)
        assert done.returncode == 1 and "INCOMPLETE: the journal (-wal)" in done.stdout


@pytest.mark.parametrize("cut", [0, 1, 4096])
def test_what_an_earlier_journal_left_behind_is_no_doubt(files, tmp_path, cut):
    """SQLite starts the journal over from its beginning; older frames, with other salts, stay behind the new ones."""
    mod, source, _ = files
    core, left = CoreService(str(source), profile="lab"), tmp_path / "left.db"
    for n in range(8):
        core.ingest(weather(n), NOW + timedelta(minutes=n))
    core.db.execute("PRAGMA wal_checkpoint(RESTART)").fetchall()
    core.ingest(weather(9), NOW + timedelta(minutes=9))
    for suffix in ("", "-wal"):
        Path(f"{left}{suffix}").write_bytes(Path(f"{source}{suffix}").read_bytes())
    core.close()
    wal = Path(f"{left}-wal")
    raw = wal.read_bytes()
    assert raw[-FRAME + 8:-FRAME + 16] != raw[16:24]
    wal.write_bytes(raw[:len(raw) - cut])
    assert mod.recover(left, tmp_path / "out.db")[1:] == ([], [])


@pytest.mark.parametrize("page", ["whole", "damaged"])
@pytest.mark.parametrize("salts", ["zero", "ones", "one lower and zero", "higher", "one lower"])
def test_a_last_frame_with_other_salts_is_not_taken_for_an_older_one(files, tmp_path, salts, page):
    """The last of two settings, in a transaction of one frame and with no -shm. An older frame has a first salt a
    little lower, a made-up second one, and a checksum that does not go on from the frame before it."""
    if (salts, page) == ("one lower", "damaged"):
        pytest.skip("nothing is left to tell it from an older frame by")
    mod, source, _ = files
    left = tmp_path / "left.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute("INSERT INTO settings VALUES ('x', '1')")
        db.commit()
        db.execute("UPDATE settings SET value='2' WHERE key='x'")
        db.commit()
        for suffix in ("", "-wal"):
            Path(f"{left}{suffix}").write_bytes(Path(f"{source}{suffix}").read_bytes())
    wal = Path(f"{left}-wal")
    raw = bytearray(wal.read_bytes())
    first = int.from_bytes(raw[16:20])
    lower, higher = ((first + n & 0xFFFFFFFF).to_bytes(4) for n in (-1, 1))
    raw[-FRAME + 8:-FRAME + 16] = {"zero": bytes(8), "ones": b"\xff" * 8, "one lower and zero": lower + bytes(4),
                                   "higher": higher + b"abcd", "one lower": lower + b"abcd"}[salts]
    if page == "damaged":
        raw[-1000] ^= 1
    wal.write_bytes(raw)
    assert mod.read_wal(wal)[0] == 1
    done = run("recover", left, tmp_path / "out.db")
    assert done.returncode == 1 and "INCOMPLETE: the journal (-wal)" in done.stdout


def test_leftovers_of_several_earlier_journals_are_no_doubt(files, tmp_path):
    mod, source, _ = files
    core = CoreService(str(source), profile="lab")
    for size in (12, 6, 2, 1):
        for n in range(size):
            core.set_retention({"standard": 100 + size + n}, NOW, "ann")
        core.db.execute("PRAGMA wal_checkpoint(RESTART)").fetchall()
    core.set_retention({"standard": 50}, NOW, "ann")
    wal = tmp_path / "copy-wal"
    wal.write_bytes(Path(f"{source}-wal").read_bytes())
    core.close()
    raw = wal.read_bytes()
    assert len({raw[n + 8:n + 16] for n in range(32, len(raw), FRAME)}) >= 4
    assert mod.read_wal(wal) == (1, 0, False)


def kill_in_a_transaction(path):
    """A process that is really killed (SIGKILL) after part of a transaction was written to the journal."""
    code = ("import sqlite3, sys, time; db = sqlite3.connect(sys.argv[1]); db.execute('PRAGMA cache_size=2')\n"
            "db.execute(\"INSERT INTO settings VALUES ('done', '1')\"); db.commit()\n"
            "for n in range(200): db.execute('INSERT INTO settings VALUES (?, ?)', (f'k{n}', 'v' * 900))\n"
            "print('written', flush=True); time.sleep(60)")
    child = subprocess.Popen([sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline() == "written\n"
    finally:
        child.kill()
        child.wait()
        child.stdout.close()


def test_an_ordinary_kill_in_a_transaction_is_no_doubt(files, tmp_path):
    mod, source, snap = files
    mod.snapshot(source, snap)
    kill_in_a_transaction(source)
    index = Path(f"{source}-shm")
    assert mod.read_wal(Path(f"{source}-wal"), index) == (1, 0, True)
    for args in (("recover", source, tmp_path / "out.db"), ("changes", snap, source)):
        done = run(*args)
        assert done.returncode == 0 and "INCOMPLETE" not in done.stdout, done.stdout + done.stderr
    assert "not finished" in run("recover", source, tmp_path / "again.db").stdout
    with closing(sqlite3.connect(tmp_path / "out.db")) as db:
        assert db.execute("SELECT count(*) FROM settings WHERE key='done' OR key LIKE 'k%'").fetchone() == (1,)
    raw = Path(f"{source}-wal").read_bytes()  # the same without any commit: a zeroed index is not a word of SQLite
    Path(f"{source}-wal").write_bytes(raw[:32 + 100])
    index.write_bytes(bytes(32768))
    assert run("recover", source, tmp_path / "zero.db").returncode == 1
    Path(f"{source}-wal").write_bytes(raw)
    index.unlink()
    assert run("recover", source, tmp_path / "third.db").returncode == 1


def test_the_index_of_the_journal_tells_a_commit_that_was_cut_off_from_one_that_was_never_written(files, tmp_path):
    """After a full disk or a kill the -shm file is still there, and SQLite notes in it what was committed."""
    mod, source, _ = files
    core, left = CoreService(str(source), profile="lab"), tmp_path / "left.db"
    wal, index = Path(f"{left}-wal"), Path(f"{left}-shm")

    def keep():
        for suffix in ("", "-wal", "-shm"):
            Path(f"{left}{suffix}").write_bytes(Path(f"{source}{suffix}").read_bytes())
    for n in range(3):
        core.ingest(weather(n), NOW + timedelta(minutes=n))
    keep()
    earlier = index.read_bytes()
    assert mod.recover(left, tmp_path / "0.db")[1:] == ([], [])
    core.ingest(weather(3), NOW + timedelta(minutes=3))
    keep()
    core.close()
    raw, first, last = last_transaction(wal)
    assert last > first  # several pages
    wal.write_bytes(raw[:-16])
    _, doubts, _ = mod.recover(left, tmp_path / "1.db")
    assert doubts  # the index knows of it: it was confirmed
    index.write_bytes(earlier)  # as if it had been interrupted before the commit was done
    result, doubts, notes = mod.recover(left, tmp_path / "2.db")
    assert result[0] == 4 and doubts == [] and "not finished" in notes[0]
    for n, bad in enumerate((bytes(48) + earlier[48:], bytes(len(earlier)), b"")):  # none of these settles anything
        index.write_bytes(bad)
        assert mod.recover(left, tmp_path / f"bad-{n}.db")[1]
    index.write_bytes(earlier)
    for size in (32 + first * FRAME + 100, 32 + last * FRAME):  # in the middle, and exactly before the last frame
        wal.write_bytes(raw[:size])
        assert mod.recover(left, tmp_path / f"{size}.db")[1] == []


def test_the_index_shows_a_transaction_that_is_missing_as_a_whole(files, tmp_path):
    mod, source, _ = files
    core, left = CoreService(str(source), profile="lab"), tmp_path / "left.db"
    for n in range(3):
        core.ingest(weather(n), NOW + timedelta(minutes=n))
    for suffix in ("", "-wal", "-shm"):
        Path(f"{left}{suffix}").write_bytes(Path(f"{source}{suffix}").read_bytes())
    core.close()
    raw, first, _ = last_transaction(Path(f"{left}-wal"))
    Path(f"{left}-wal").write_bytes(raw[:32 + first * FRAME])
    assert mod.recover(left, tmp_path / "out.db")[1]


def test_a_journal_that_is_gone_without_a_trace_is_mentioned(killed):
    _, snap, left, wal, target = killed
    wal.unlink()
    assert "leaves no trace" in run("recover", left, target).stdout
    changes = run("changes", snap, left)
    assert "Note: the audit source reaches up to 2026-01-06T00:00:00Z" in changes.stdout
    assert "can leave no trace" in changes.stdout


def test_the_journal_is_read_as_sqlite_reads_it(tmp_path, monkeypatch):
    """Old pages behind a journal that was started over, and a transaction that was rolled back, are not a loss."""
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import core_snapshot as mod
    path, wal = tmp_path / "x.db", tmp_path / "x.db-wal"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA cache_size=5")
        db.execute("CREATE TABLE t (v)")
        db.commit()
        assert mod.read_wal(wal) == (1, 0, False)
        for _ in range(20):
            db.execute("INSERT INTO t VALUES (?)", ("a" * 3000,))
            db.commit()
        assert mod.read_wal(wal) == (21, 0, False)
        db.execute("PRAGMA wal_checkpoint(RESTART)")
        db.execute("INSERT INTO t VALUES (1)")
        db.commit()
        assert mod.read_wal(wal) == (1, 0, False)  # 20 older ones lie behind it
        db.executemany("INSERT INTO t VALUES (?)", [("b" * 3000,)] * 60)  # more than the cache: written before commit
        db.rollback()
        db.execute("INSERT INTO t VALUES (2)")
        db.commit()
        assert mod.read_wal(wal, tmp_path / "x.db-shm") == (2, 0, True)
        assert mod.read_wal(wal) == (2, None, True)  # the index alone shows that the rest was never committed
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert mod.read_wal(wal) == (0, 0, False)


def test_accounts_are_recovered_from_an_unfinished_change(accounts, tmp_path):
    mod, source, target = accounts
    left, db = tmp_path / "auth-left.db", sqlite3.connect(source, isolation_level=None)
    db.execute("PRAGMA cache_size=1")
    db.execute("BEGIN IMMEDIATE")
    db.executemany("INSERT INTO failures VALUES (?, ?)", [("k" * 500, n) for n in range(200)])
    db.execute("DELETE FROM users")
    for suffix in ("", "-journal"):
        Path(f"{left}{suffix}").write_bytes(Path(f"{source}{suffix}").read_bytes())
    db.execute("ROLLBACK")
    db.close()
    done = run("recover", left, target, "--accounts")
    assert done.returncode == 0 and done.stdout.startswith("2 accounts, 1 admin"), done.stdout + done.stderr
    assert mod.snapshot(target, accounts=True)[:2] == (2, 1)
    journal = Path(f"{left}-journal")
    committed = Path(source).read_bytes()
    for name, data in (("not-synced", bytes(12) + journal.read_bytes()[12:]), ("zeros", bytes(600)), ("empty", b"")):
        (tmp_path / name).write_bytes(committed)  # SQLite passes over a journal that does not begin (`hasHotJournal`)
        Path(f"{tmp_path / name}-journal").write_bytes(data)
        done = run("recover", tmp_path / name, tmp_path / f"{name}.out", "--accounts")
        assert done.returncode == 0 and done.stdout.startswith("2 accounts, 1 admin"), done.stdout + done.stderr
        assert "INCOMPLETE" not in done.stdout and mod.snapshot(tmp_path / f"{name}.out", accounts=True)[:2] == (2, 1)
    synced = journal.read_bytes()
    for name, data in (("ones", b"\xff" * 600), ("first-byte", b"\0" + synced[1:]), ("magic", bytes(8) + synced[8:])):
        assert data[:12] != bytes(12)
        journal.write_bytes(data)
        done = run("recover", left, tmp_path / f"{name}.out", "--accounts")
        assert done.returncode == 1, done.stdout + done.stderr
        (tmp_path / f"{name}.d").mkdir()
        assert "rollback journal" in mod.work_copy(left, tmp_path / f"{name}.d")[1][0]
    journal.write_bytes(b"\xff" * 600)
    assert run("recover", left, tmp_path / "bad.db", "--accounts").returncode == 1


# -- going back to a snapshot without losing what was stored since -----------------------------------------
def two_states(mod, source, target, tmp_path):
    """(a snapshot restored, the database that went on after it)"""
    mod.snapshot(source, target)
    restored = tmp_path / "restored.db"
    mod.snapshot(target, restored)
    return restored


def test_carry_adds_what_was_stored_since_with_its_receipt_time(files, tmp_path):
    mod, source, target = files
    restored = two_states(mod, source, target, tmp_path)
    core = CoreService(str(source))
    for n in (3, 1, 2):
        assert core.ingest(weather(n), NOW + timedelta(minutes=10 + n)) == "accepted"
    with core.db:  # a schema this code does not know: only the events are read
        core.db.execute("UPDATE settings SET value='99' WHERE key='schema_version'")
        core.db.execute("ALTER TABLE events ADD COLUMN later TEXT")
    want = core.db.execute("SELECT event_id, received_at, body FROM events ORDER BY rowid").fetchall()
    core.close()
    for args in ((source,), (source, tmp_path / "new.db")):
        done = run("verify" if len(args) == 1 else "recover", *args)
        assert done.returncode == 1 and "a newer version of SignalWeave wrote this database" in done.stderr
    before = source.read_bytes()
    done = run("carry", source, restored)
    assert done.returncode == 0 and done.stdout.startswith("3 events carried over\n4 events, audit tail"), done.stdout
    assert source.read_bytes() == before
    core = CoreService(str(restored))
    assert core.db.execute("SELECT event_id, received_at, body FROM events ORDER BY rowid").fetchall() == want
    assert core.verify_audit() and core.verify_rollups()
    assert core.db.execute("SELECT kind, detail FROM audit ORDER BY id DESC LIMIT 1").fetchone() == (
        "restore.carried", '{"events": 3, "refused": 0}')
    core.close()
    assert run("carry", source, restored).stdout.startswith("0 events carried over")  # again adds nothing


def test_carry_says_from_when_to_when_counts_are_missing_if_there_were_deletions(files, tmp_path):
    """The record of a deletion since the snapshot is not taken over, so the counts of that time must not pass for
    complete (ADR-0029)."""
    mod, source, target = files
    restored = two_states(mod, source, target, tmp_path)
    core = CoreService(str(source), node_rate=0)
    for minutes in range(0, 180, 5):
        e = make_event(event_type="sensor.health", when=NOW + timedelta(minutes=minutes), sensor_id="porch-cam",
                       node_id="pi", adapter="edge", synthetic=False, metadata={"state": "ok"})
        assert core.ingest(json.dumps(e.to_dict()), NOW + timedelta(minutes=minutes)) == "accepted"
    core.audit(NOW + timedelta(minutes=170), "data.deleted", {
        "by": "ann", "since": format_ts(NOW + timedelta(minutes=30)), "until": format_ts(NOW + timedelta(minutes=60)),
        "prefix": "vision.", "removed": 4})
    core.close()
    assert run("carry", source, restored).returncode == 0
    core = CoreService(str(restored))
    (detail,) = core.db.execute("SELECT detail FROM audit ORDER BY id DESC LIMIT 1").fetchone()
    d = json.loads(detail)
    assert parse_ts(d["since"]) <= NOW + timedelta(minutes=30) and parse_ts(d["until"]) == NOW + timedelta(minutes=175)
    cameras.update(core, NOW + timedelta(minutes=180))
    got = coverage(core, NOW, NOW + timedelta(minutes=175), NOW + timedelta(minutes=175), Scope(("vision.person.",)))
    assert [(s.state, s.missing[0][2]) for s in got.site] == [("unknown", "deleted")]
    core.close()


@pytest.fixture
def many(files, tmp_path):
    """(module, a database with 200 events that the restored snapshot lacks, that snapshot)"""
    mod, source, target = files
    restored = two_states(mod, source, target, tmp_path)
    core = CoreService(str(source), node_rate=0)
    core.throwaway_data()
    for n in range(200):
        assert core.ingest(weather(n), NOW + timedelta(minutes=n)) == "accepted"
    core.set_retention({"standard": 365}, NOW, "ann")
    core.close()
    return mod, source, restored


@pytest.mark.parametrize("pages", [0, 8])
def test_carry_fails_when_the_target_cannot_be_written(many, monkeypatch, capsys, pages):
    """Part of the events with a doubt would be taken for all that could be read, and put in place of the original."""
    mod, source, restored = many

    class Small(CoreService):
        def __init__(self, *args, **kw):
            super().__init__(*args, **kw)
            self.db.execute(f"PRAGMA max_page_count={self.db.execute('PRAGMA page_count').fetchone()[0] + pages}")
    monkeypatch.setattr(mod, "CoreService", Small)
    monkeypatch.setattr(sys, "argv", ["core_snapshot.py", "carry", str(source), str(restored)])
    with pytest.raises(SystemExit) as end:
        mod.main()
    out = capsys.readouterr()
    assert end.value.code == 1 and "carried over" not in out.out
    assert "Snapshot failed (OperationalError)" in out.err


def test_carry_takes_a_damaged_page_of_the_source_for_a_doubt(many):
    mod, source, restored = many
    with closing(sqlite3.connect(source)) as db:
        (page,) = db.execute("SELECT max(pageno) FROM dbstat WHERE name='events' AND pagetype='leaf'").fetchone()
    with source.open("r+b") as f:
        f.seek((page - 1) * 4096)
        f.write(b"\xff" * 4096)
    done = run("carry", source, restored)
    assert done.returncode == 1 and "INCOMPLETE: part of the events of the replaced database" in done.stdout
    assert 1 < mod.snapshot(restored)[0] < 201


@pytest.mark.parametrize("code, doubt", [(sqlite3.SQLITE_CORRUPT, True), (sqlite3.SQLITE_IOERR_READ, True),
                                         (sqlite3.SQLITE_FULL, False), (sqlite3.SQLITE_CANTOPEN, False),
                                         (sqlite3.SQLITE_IOERR_WRITE, False), (sqlite3.SQLITE_IOERR_SHMSIZE, False)])
def test_a_fault_of_the_working_copy_is_not_a_fault_of_the_source(files, code, doubt):
    """With a journal beside it a copy of the source is read, on the disk of the target: it can be that disk."""
    exc = sqlite3.OperationalError("x")
    exc.sqlite_errorcode = code

    class Broken:
        def execute(self, *_):
            raise exc
    doubts: list[str] = []
    if doubt:
        assert list(files[0]._stored_events(Broken(), doubts)) == [] and len(doubts) == 1
        with pytest.raises(ValueError):
            files[0]._longer_retention(Broken(), None)
    else:
        for use in (lambda: list(files[0]._stored_events(Broken(), doubts)),
                    lambda: files[0]._longer_retention(Broken(), None)):
            with pytest.raises(sqlite3.OperationalError):
                use()
        assert doubts == []


def test_carry_erases_again_what_a_withdrawal_erased(files, tmp_path):
    mod, source, target = files
    core = CoreService(str(source))
    assert core.ingest(presence(1, present=True), NOW + timedelta(minutes=1)) == "accepted"
    core.close()
    restored = two_states(mod, source, target, tmp_path)
    core = CoreService(str(source))
    assert core.ingest(presence(5, present=False, withdrawn=True), NOW + timedelta(minutes=5)) == "accepted"
    core.close()
    assert run("carry", source, restored).returncode == 0
    with closing(sqlite3.connect(restored)) as db:
        rows = db.execute("SELECT body FROM events WHERE event_type='presence.enrolled_device'").fetchall()
        assert len(rows) == 1 and json.loads(rows[0][0])["metadata"]["withdrawn"] is True
        assert db.execute("SELECT count(*) FROM presence_withdrawals").fetchone() == (1,)


def test_carry_says_what_core_refused(files, tmp_path):
    mod, source, target = files
    restored = two_states(mod, source, target, tmp_path)
    with closing(sqlite3.connect(source)) as db:
        db.execute("INSERT INTO events SELECT 'other', ts, node_id, sensor_id, event_type, stage, zone, retention, "
                   "privacy, synthetic, received_at, '{}' FROM events")
        db.commit()
    done = run("carry", source, restored)
    assert done.returncode == 1 and "INCOMPLETE: core refused 1 of the events" in done.stdout
    assert mod.snapshot(restored)[0] == 1


@pytest.mark.parametrize("snapshot_days, live_days, kept", [
    ({"standard": 30}, {"standard": 365}, 365), ({"standard": 365}, {"standard": 30}, 365),
    ({}, {"standard": 365}, 365)])
def test_the_first_sweep_after_carry_removes_nothing_that_the_longer_setting_keeps(files, tmp_path, snapshot_days,
                                                                                    live_days, kept):
    """Core sweeps as soon as it starts, before anyone can set the retention again."""
    mod, source, target = files
    now = NOW + timedelta(days=59)
    core = CoreService(str(source), node_rate=0)
    if snapshot_days:
        core.set_retention(snapshot_days, NOW, "ann")
    core.close()
    restored = two_states(mod, source, target, tmp_path)
    core = CoreService(str(source), node_rate=0)
    core.set_retention(live_days, NOW, "ann")
    for n in range(1, 60):
        at = NOW + timedelta(days=n)
        assert core.ingest(weather(n, when=at), at) == "accepted"
    core.close()
    done = run("carry", source, restored)
    assert done.returncode == 0 and done.stdout.startswith("59 events carried over\n60 events"), done.stdout
    longer = live_days["standard"] == kept
    assert ("Retention: standard 365 days" in done.stdout) == longer
    core = CoreService(str(restored))
    assert core.retention.days["standard"] == kept and core.verify_audit()
    assert core.apply_retention(now) == 0 and len(core.events()) == 60
    core.close()


@pytest.mark.parametrize("value", ["{", "[]", '{"standard": "long"}', '{"standard": 0}', '{"standard": 99999}', "5"])
def test_carry_does_not_take_an_unusable_retention_setting(files, tmp_path, value):
    mod, source, target = files
    restored = two_states(mod, source, target, tmp_path)
    with closing(sqlite3.connect(source)) as db:
        db.execute("INSERT INTO settings VALUES ('retention_days', ?)", (value,))
        db.commit()
    done = run("carry", source, restored)
    assert done.returncode == 1 and "INCOMPLETE: how long the replaced database kept data cannot be read" in done.stdout
    core = CoreService(str(restored))
    assert core.db.execute("SELECT 1 FROM settings WHERE key='retention_days'").fetchone() is None
    core.close()


def test_a_retention_category_of_a_newer_version_is_left_out(files, tmp_path):
    mod, source, target = files
    restored = two_states(mod, source, target, tmp_path)
    with closing(sqlite3.connect(source)) as db:
        db.execute("INSERT INTO settings VALUES ('retention_days', '{\"new\": 5, \"standard\": 400}')")
        db.commit()
    done = run("carry", source, restored)
    assert done.returncode == 0 and "Retention: standard 400 days," in done.stdout, done.stdout
    core = CoreService(str(restored))
    assert core.retention.days["standard"] == 400 and "new" not in core.retention.days
    core.close()


# -- a server from before the node list could forget a node (e209080 and earlier) --------------------------
def test_a_database_from_before_forgotten_nodes_is_copied_and_restored(files, tmp_path):
    mod, source, target = files
    with closing(sqlite3.connect(source)) as db:
        db.execute("DROP TABLE attention_forgotten")
        db.execute("DELETE FROM settings WHERE key='schema_version'")
        db.commit()
    for args in (("verify", source), ("backup", source, target), ("recover", source, tmp_path / "recovered.db"),
                 ("restore", target, tmp_path / "restored.db")):
        done = run(*args)
        assert done.returncode == 0 and "1 events" in done.stdout, (args[0], done.stderr)
    core = CoreService(str(tmp_path / "restored.db"))  # this version adds what is missing
    assert core.forgotten_nodes() == set() and core.verify_audit()
    core.close()
    assert mod.snapshot(tmp_path / "restored.db")[0] == 1


def test_a_database_with_the_schema_marker_must_have_every_table(files):
    mod, source, _ = files
    with closing(sqlite3.connect(source)) as db:
        db.execute("DROP TABLE attention_forgotten")
        db.commit()
    with pytest.raises(mod.Refused):
        mod.snapshot(source)
