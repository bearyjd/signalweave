"""Destructive checks run exclusively in disposable directories."""
import errno
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest
from signalweave_core import CoreService
from signalweave_events import make_event

pytestmark = pytest.mark.sqlite_only(reason="SQLite offline file operations")
NOW = datetime(2026, 1, 6, tzinfo=timezone.utc)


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
