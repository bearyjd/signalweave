"""Maintenance results recorded on 76e03fd. Database size depends on the backend and indexes."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_core import CoreService
from signalweave_core.privacy_surface import forget, forget_count
from signalweave_events import format_ts, make_event

GOLDEN = Path(__file__).parent / "golden" / "perf_maintenance.json"


def test_maintenance_golden():
    core = CoreService(profile="lab")
    now = datetime(2026, 1, 5, 12, 0, 0, 500000, tzinfo=timezone.utc)
    cutoff = now - timedelta(days=1)
    for kind, meta in (("gps.fix", {"fix": "3d"}), ("sensor.health", {"state": "ok", "poll_ms": 1}),
                       ("node.status", {"remote_settings": False, "commands_refused": 0})):
        for i, offset in enumerate((-1, -0.1, 0, 1)):
            at = cutoff + timedelta(seconds=offset)
            event = make_event(sensor_id=f"s{i}", node_id="node", event_type=kind, adapter="a",
                               when=at, synthetic=True, metadata=meta)
            received = cutoff - timedelta(seconds=offset)
            assert core.ingest(json.dumps(event.to_dict()), received) == "accepted"

    def stats():
        data = core.storage_stats()
        for size in ("database_bytes", "used_bytes", "reusable_bytes", "free_disk_bytes"):
            del data[size]
        return data

    days = dict.fromkeys(core.retention.days, 1)
    result = {"empty_preview": core.retention_preview(dict.fromkeys(days, 10), now),
              "before": stats(), "preview": core.retention_preview(days, now)}
    days["audit"] = 365
    core.set_retention(days, now, "operator")
    result["removed"] = core.apply_retention(now)
    result["after"] = stats()
    result["kept"] = core.db.execute("SELECT event_type, sensor_id FROM events ORDER BY 1, 2").fetchall()
    since = format_ts(cutoff + timedelta(seconds=1))
    result["forget"] = forget_count(core, since=since)
    result["forgotten"] = forget(core, now, "operator", since=since, expect=result["forget"]["count"])
    result["deleted"] = core.delete_events(now, "operator", since=format_ts(cutoff), until=since, prefix="gps.")
    result["final"] = stats()
    result["audit"] = core.audit_log()
    core.close()
    actual = json.dumps(result, indent=2) + "\n"
    assert actual == GOLDEN.read_text()


def add_weather(core, when, sensor):
    event = make_event(sensor_id=sensor, node_id="node", event_type="weather.observation",
                       adapter="a", when=when, synthetic=True, metadata={"temp_c": 1, "raining": True})
    assert core.ingest(json.dumps(event.to_dict()), when) == "accepted"


@pytest.mark.sqlite_only(reason="SQLite transactional trigger replacement and writer lock")
def test_bulk_expiry_rollback_and_exclusion(tmp_path):
    path = str(tmp_path / "core.db")
    core = CoreService(path, profile="lab")
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    later = start + timedelta(days=900)
    add_weather(core, start, "old")
    other = sqlite3.connect(path, timeout=0)
    attempts = []

    def trace(sql):
        if sql.startswith("DROP TRIGGER"):
            try:
                other.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                attempts.append(str(error))

    core.db.set_trace_callback(trace)
    core.db.set_authorizer(lambda op, *_: sqlite3.SQLITE_DENY if op == sqlite3.SQLITE_CREATE_TRIGGER
                           else sqlite3.SQLITE_OK)
    with pytest.raises(sqlite3.DatabaseError, match="authorized"):
        core.apply_retention(later)
    core.db.set_authorizer(None)
    assert attempts == ["database is locked"]
    assert core.audit_log() == []
    assert core.db.execute("SELECT COUNT(*) FROM events").fetchone() == (1,)
    assert core.verify_rollups()
    assert core.db.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='rollup_weather_remove'").fetchone() == (1,)
    assert core.apply_retention(later) == 1
    assert core.db.execute("PRAGMA secure_delete").fetchone() == (1,)
    assert core.verify_rollups()
    add_weather(core, later, "new")
    assert core.delete_events(later, "operator", since=format_ts(later),
                              until=format_ts(later + timedelta(seconds=1))) == 1
    assert core.verify_rollups()
    other.close()
    core.close()


def test_unknown_retention_survives_even_when_all_known_rows_expire():
    core = CoreService(profile="lab")
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    add_weather(core, start, "old")
    add_weather(core, start, "unknown")
    core.db.execute("UPDATE events SET retention='unknown' WHERE sensor_id='unknown'")
    core.db.commit()
    assert core.apply_retention(start + timedelta(days=900)) == 1
    assert core.db.execute("SELECT sensor_id FROM events").fetchall() == [("unknown",)]
    assert core.verify_rollups()
    core.close()


def test_range_delete_rolls_back_with_audit(monkeypatch):
    core = CoreService(profile="lab")
    now = datetime(2026, 1, 5, tzinfo=timezone.utc)
    add_weather(core, now, "test")
    before = core.events()

    def failed(*args):
        raise OSError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(core, "_audit_row", failed)
        with pytest.raises(OSError):
            core.delete_events(now, "operator", since=format_ts(now), until=format_ts(now + timedelta(days=1)))
    assert core.events() == before
    assert core.verify_rollups() and core.verify_audit()
    assert core.delete_events(now, "operator", since=format_ts(now), until=format_ts(now + timedelta(days=1))) == 1
    assert not core.events() and core.verify_rollups() and core.verify_audit()
    core.close()


@pytest.mark.sqlite_only(reason="SQLite partial index and LIKE semantics")
def test_camera_index_preserves_order_source_case_and_custom_suffix(tmp_path):
    core = CoreService(str(tmp_path / "index.db"), profile="lab")
    now = datetime(2026, 1, 5, tzinfo=timezone.utc)
    for i, sensor in enumerate(("a-cam", "b-CAM", "c-cam", "a-other", "test_cam")):
        event = make_event(sensor_id=sensor, node_id="node", event_type="sensor.health", when=now, adapter="a",
                           synthetic=True, metadata={"state": "ok", "poll_ms": i})
        assert core.ingest(json.dumps(event.to_dict()), now) == "accepted"

    def queries():
        return [core.camera_health_brief(format_ts(now), suffix, synthetic=source)
                for suffix in ("-cam", "_cam", "-other", "") for source in (None, False, True)]

    indexed = queries()
    assert len(indexed[0]) == 3 and not indexed[1] and indexed[0] == indexed[2]
    core.db.execute("DROP INDEX ix_camera_brief")
    assert queries() == indexed
    core.close()
