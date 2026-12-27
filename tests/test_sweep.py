"""The sweep for a hidden transmitter (ADR-0047). Synthetic only: no radio is used."""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_adapter_sdr import SpectrumAdapter
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core.service import CoreService
from signalweave_events import make_event, validate_event
from signalweave_events.privacy import permitted
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
HOME = [{"name": "home", "center_hz": 915e6, "sample_rate": 2e6}]
SWEEP = [{"name": "low", "center_hz": 433e6, "sample_rate": 2e6}, {"name": "high", "center_hz": 2.437e9,
                                                                   "sample_rate": 2e6}]


def radio(**sweep) -> SpectrumAdapter:
    a = SpectrumAdapter("s", "n", {"source": "synthetic", "bands": HOME, "period_s": 60,
                                   "sweep": {"bands": SWEEP, **sweep}})
    a.start()
    return a


def at(seconds: float) -> datetime:
    return NOW + timedelta(seconds=seconds)


def test_a_sweep_sends_levels_only_and_ends_by_itself():
    a = radio(for_s=10)
    first = a.poll(NOW)
    assert [(e.event_type, e.metadata["band"]) for e in first] == [("rf.sweep", "low"), ("rf.sweep", "high")]
    for e in first:
        assert e.retention_category == "short" and set(e.metadata) == {"band", "center_hz", "power_dbm", "occupancy"}
        assert validate_event(e.to_dict()) == [] and permitted(e.to_dict(), "production") is None
    assert a.poll(at(0.5)) == [] and a.poll(at(1))
    after = a.poll(at(10))
    assert {e.event_type for e in after} == {"rf.band_power", "rf.spectrum"}
    assert {e.metadata["band"] for e in after} == {"home"}
    assert a.poll(at(30)) == []


def test_started_again_it_sweeps_again():
    a = radio(for_s=10)
    a.poll(NOW)
    a.poll(at(20))
    a.stop()
    a.start()
    assert {e.event_type for e in a.poll(at(21))} == {"rf.sweep"}


@pytest.mark.parametrize("sweep", [{"bands": []}, {"for_s": 0}, {"for_s": 7201}, {"period_s": "1"},
                                   {"bands": [{"name": "x"}]}, {"source": "file"}])
def test_a_bad_sweep_table_is_refused(sweep):
    with pytest.raises(ValueError):
        radio(**sweep)


@pytest.fixture
def server(tmp_path):
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    core = CoreService(db)
    now = datetime.now(timezone.utc)
    for e in radio().poll(now) + [make_event(sensor_id="n-s", node_id="n", event_type="rf.band_power", when=now,
                                             adapter="spectrum", synthetic=True,
                                             metadata={"band": "home", "power_dbm": -50.0, "noise_floor_dbm": -60.0,
                                                       "occupancy": 0.1})]:
        assert core.ingest(json.dumps(e.to_dict()).encode(), datetime.now(timezone.utc)) == "accepted"
    core.close()
    store = AuthStore(auth)
    for role in ("viewer", "operator"):
        store.set_user(role, "correct horse battery", role)
    app = create_app(db, auth, secure_cookie=False)

    def client(role):
        c = TestClient(app, base_url="http://localhost")
        r = c.post("/api/login", json={"username": role, "password": "correct horse battery"},
                   headers={"X-SignalWeave": "1"})
        assert r.status_code == 200
        return c
    return client


def test_an_operator_reads_the_sweep(server):
    out = server("operator").get("/api/sweep").json()
    assert set(out["bands"]) == {"low", "high"} and out["simulated"] is True
    assert server("operator").get("/api/sweep?seconds=601").status_code == 422


def test_a_viewer_cannot_tell_that_there_was_a_sweep(server):
    v = server("viewer")
    assert v.get("/api/sweep").status_code == 403
    for path in ("/api/events?limit=100", "/api/rf", "/api/summary", "/api/sensors", "/api/history/choices",
                 "/api/digest"):
        text = v.get(path).text
        assert "rf.sweep" not in text and '"low"' not in text, path
    assert v.get("/api/rf").json()["provenance"] == {"real": 0, "simulated": 1}


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_rows_of_the_meter():
    script = (ROOT / "apps/api/signalweave_api/static/sweep.js").read_text() + '''
const data = { until: "2026-01-05T12:01:00Z", bands: { b: [["2026-01-05T12:00:00Z", -20],
  ["2026-01-05T12:00:10Z", -50]], a: [["2026-01-05T12:00:59Z", -40]] } };
const peaks = {}, latest = {};
console.log(JSON.stringify([sweepRows(data, peaks, { a: -55 }, latest), peaks, latest]));'''
    rows, peaks, latest = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True,
                                                    check=True).stdout)
    assert [r["band"] for r in rows] == ["a", "b"]
    assert rows[0] == {"band": "a", "power": -40, "old": 1, "peak": -40, "above": 15}
    assert rows[1] == {"band": "b", "power": -50, "old": 50, "peak": -20, "above": None}
    assert peaks == {"a": -40, "b": -20} and latest == {"a": -40, "b": -50}
