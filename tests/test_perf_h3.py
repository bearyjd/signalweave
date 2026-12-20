"""Hotspot H3 (Activity analytics): the latest description of each sensor read in SQL, a covering index for the
provenance counts, and timestamps parsed once. Output equality is in test_perf_golden_activity.py."""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_core import CoreService
from signalweave_events import make_event

T0 = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


def describe(core, node, sensor, at, event_id, meta, synthetic=False):
    e = make_event(sensor_id=sensor, node_id=node, event_type="sensor.adapter", when=at, adapter="a",
                   metadata={"adapter": "x", "version": "1.0.0", "synthetic": synthetic, **meta}, synthetic=synthetic)
    d = e.to_dict()
    d["event_id"] = event_id
    assert core.ingest(json.dumps(d), at) == "accepted"


def reference(core, synthetic):  # what the callers did: every event, oldest first, the last one wins
    latest = {}
    for e in core.events("sensor.adapter", synthetic=synthetic):
        latest[e["node_id"], e["sensor_id"]] = e
    return latest


def test_latest_adapter_events_equal_the_full_scan_and_read_few_rows(tmp_path):
    core = CoreService(str(tmp_path / "c.db"))
    for i in range(30):
        describe(core, "n1", "cam", T0 + timedelta(minutes=i), f"a{i:07d}", {"vision_events": i % 2 == 0})
    describe(core, "n1", "cam", T0 - timedelta(days=3), "zzzzzzzz", {"vision_events": True})  # clock step: older, later id
    describe(core, "n1", "cam", T0 + timedelta(minutes=29), "a0000029b", {"vision_events": False})  # same time, later id
    describe(core, "n1", "gps", T0, "g0000001", {}, synthetic=True)
    describe(core, "n2", "cam", T0, "a0000000", {"vehicle_events": False}, synthetic=True)
    for synthetic in (None, True, False):
        got = core.latest_sensor_adapters(synthetic=synthetic)
        assert got == reference(core, synthetic), synthetic
    assert core.latest_sensor_adapters()["n1", "cam"]["event_id"] == "a0000029b"
    # the bodies of the older descriptions are never parsed
    calls = []
    real = json.loads
    import signalweave_core.service as svc
    svc.json = type("J", (), {"loads": staticmethod(lambda s: calls.append(1) or real(s)), "dumps": json.dumps})
    try:
        core.latest_sensor_adapters()
    finally:
        svc.json = json
    assert len(calls) == 3
    assert core.latest_sensor_adapters(synthetic=None) == core.latest_sensor_adapters()


def test_provenance_counts_are_answered_from_a_covering_index(tmp_path):
    core = CoreService(str(tmp_path / "c.db"))
    plan = " ".join(r[3] for r in core.db.execute(
        "EXPLAIN QUERY PLAN SELECT synthetic, COUNT(*) FROM events WHERE ts>=? AND event_type>=? AND event_type<? "
        "GROUP BY synthetic", ("2026", "weather.", "weather/")))
    assert "COVERING INDEX" in plan.upper(), plan


def test_the_index_is_in_both_schemas():
    for f in ("apps/core/signalweave_core/service.py", "apps/core/signalweave_core/storage_pg.py"):
        assert re.search(r"CREATE INDEX IF NOT EXISTS ix_events_type_ts_syn ON events\(event_type, ts, synthetic\)",
                         (ROOT / f).read_text()), f


def test_an_existing_database_gets_the_index_on_open(tmp_path):
    path = str(tmp_path / "c.db")
    CoreService(path).close()
    import sqlite3
    con = sqlite3.connect(path)
    con.execute("DROP INDEX ix_events_type_ts_syn")
    con.commit()
    con.close()
    core = CoreService(path)
    assert core.db.execute("SELECT 1 FROM sqlite_master WHERE name='ix_events_type_ts_syn'").fetchone()


@pytest.mark.parametrize("n", [3])
def test_parse_cache_returns_equal_values(n):
    from signalweave_analytics import metrics
    from signalweave_events import parse_ts
    for s in ("2026-03-01T12:00:00Z", "2026-03-01T12:00:00.250000Z", "2026-03-01T14:00:00+02:00"):
        assert metrics.parse_ts(s) == parse_ts(s) and metrics.parse_ts(s).tzinfo == parse_ts(s).tzinfo
