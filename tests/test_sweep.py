"""The sweep for a hidden transmitter (ADR-0047). Synthetic only: no radio is used."""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_adapter_sdr import SpectrumAdapter
from signalweave_adapter_sdr.spectrum import SyntheticIq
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
CONFIG = {"source": "synthetic", "bands": HOME, "period_s": 60, "gain_db": 20}


def radio(source=None, **sweep) -> SpectrumAdapter:
    a = SpectrumAdapter("s", "n", {**CONFIG, "sweep": {"bands": SWEEP, "gain_db": 30, **sweep}}, source=source)
    a._clock = lambda: a.seconds
    a.seconds = 0.0
    a.start()
    return a


def at(seconds: float) -> datetime:
    return NOW + timedelta(seconds=seconds)


def poll(a: SpectrumAdapter, seconds: float) -> list:
    a.seconds = seconds
    return a.poll(at(seconds))


def what(events) -> set:
    return {(e.event_type, e.metadata["band"]) for e in events}


USUAL = {("rf.band_power", "home"), ("rf.spectrum", "home")}
SEARCHED = {("rf.sweep", "low"), ("rf.sweep", "high")}


def test_a_sweep_goes_between_the_usual_rounds_and_ends_by_itself():
    a = radio(for_s=100)
    assert what(poll(a, 0)) == USUAL  # nothing is lost of what the radio records of its place
    first = poll(a, 0.1)
    assert what(first) == SEARCHED
    for e in first:
        assert e.retention_category == "short"
        assert set(e.metadata) == {"band", "center_hz", "power_dbm", "occupancy", "band_count"}
        assert e.metadata["band_count"] == 2
        assert validate_event(e.to_dict()) == [] and permitted(e.to_dict(), "production") is None
    assert poll(a, 0.5) == [] and what(poll(a, 1.1)) == SEARCHED
    assert what(poll(a, 60)) == USUAL and what(poll(a, 60.1)) == SEARCHED
    assert poll(a, 101) == [] and what(poll(a, 120)) == USUAL and poll(a, 121) == []


def test_a_wall_clock_that_jumps_does_not_end_or_restart_a_sweep():
    a = radio(for_s=100)
    poll(a, 0)
    assert what(poll(a, 1)) == SEARCHED
    a.seconds = 2
    assert what(a.poll(at(100_000))) == USUAL  # due by the wall clock
    a.seconds = 3
    assert what(a.poll(at(100_001))) == SEARCHED


def test_started_again_it_sweeps_again():
    a = radio(for_s=10)
    poll(a, 0)
    assert poll(a, 20) == []
    a.stop()
    a.start()
    poll(a, 21)
    assert what(poll(a, 22)) == SEARCHED


class Recording:
    def __init__(self, dead: float = 0.0):
        self.tuned, self.dead = [], dead

    def read(self, center_hz, sample_rate, n):
        self.tuned.append(center_hz)
        if self.dead and abs(center_hz - self.dead) < 1e6:
            raise OSError("no")
        return SyntheticIq(seed=1).read(center_hz, sample_rate, n)

    def close(self):
        pass


def test_a_sweep_is_not_tuned_to_the_frequency_that_is_asked_for():
    source = Recording()
    a = radio(source)
    a._open = lambda: source  # another gain opens the radio again
    poll(a, 0)
    poll(a, 0.1)
    assert source.tuned == [915e6, 433e6 + 250e3, 2.437e9 + 250e3]


def test_a_band_that_fails_does_not_stop_the_search_of_the_others():
    source = Recording(dead=433e6)
    a = radio(source)
    a._open = lambda: source
    poll(a, 0)
    events = poll(a, 0.1)  # no fault: health that came and went only while searching would tell of the search
    assert what(events) == {("rf.sweep", "high")} and events[0].metadata["band_count"] == 2


@pytest.mark.parametrize("sweep", [{"bands": []}, {"for_s": 0}, {"for_s": 7201}, {"period_s": "1"},
                                   {"bands": [{"name": "x"}]}, {"unknown": 1}])
def test_a_bad_sweep_table_is_refused(sweep):
    with pytest.raises(ValueError):
        radio(**sweep)


@pytest.mark.parametrize("config", [{**CONFIG, "sweep": {"bands": SWEEP}},
                                    {"source": "synthetic", "sweep": {"bands": SWEEP, "gain_db": 30}}])
def test_a_gain_that_would_be_automatic_is_refused(config):
    with pytest.raises(ValueError):
        SpectrumAdapter("s", "n", config)


@pytest.fixture
def server(tmp_path):
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    core = CoreService(db)
    now = datetime.now(timezone.utc)
    a = radio()
    a.poll(now)
    usual = make_event(sensor_id="n-s", node_id="n", event_type="rf.band_power", when=now, adapter="spectrum",
                       synthetic=True, metadata={"band": "home", "power_dbm": -50.0, "noise_floor_dbm": -60.0,
                                                 "occupancy": 0.1})
    for e in [*a.poll(now + timedelta(milliseconds=1)), usual]:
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
    assert [(r["band"], r["node"], r["sensor"]) for r in out["rows"]] == [("high", "n", "s"), ("low", "n", "s")]
    assert all(r["simulated"] and r["band_count"] == 2 and r["age_s"] < 30 and r["points"] for r in out["rows"])
    assert server("operator").get("/api/sweep?seconds=601").status_code == 422


def test_a_reading_that_was_late_or_stamped_ahead_is_not_taken_for_the_level_now(server, tmp_path):
    core = CoreService(str(tmp_path / "core.db"))
    now = datetime.now(timezone.utc)
    for node, when in (("late", now - timedelta(minutes=5)), ("ahead", now + timedelta(minutes=30))):
        e = make_event(sensor_id=f"{node}-s", node_id=node, event_type="rf.sweep", when=when, adapter="spectrum",
                       synthetic=True, retention_category="short", metadata={"band": "low", "power_dbm": -80.0})
        core.ingest(json.dumps(e.to_dict()).encode(), now)
    core.close()
    rows = {r["node"]: r for r in server("operator").get("/api/sweep").json()["rows"] if r["band"] == "low"}
    assert set(rows) >= {"n", "late"}  # one row for each node: a far one does not stand in for a near one
    assert rows["late"]["age_s"] >= 299 and rows["ahead"]["age_s"] >= 1799 and rows["n"]["age_s"] < 30


def test_a_viewer_cannot_tell_that_there_was_a_sweep(server):
    v = server("viewer")
    assert v.get("/api/sweep").status_code == 403
    for path in ("/api/events?limit=100", "/api/rf", "/api/summary", "/api/sensors", "/api/history/choices",
                 "/api/digest"):
        text = v.get(path).text
        assert "rf.sweep" not in text and '"low"' not in text, path
    assert v.get("/api/rf").json()["provenance"] == {"real": 0, "simulated": 1}


def test_the_metrics_do_not_tell_of_a_sweep(server, tmp_path):
    app = create_app(str(tmp_path / "core.db"), str(tmp_path / "auth.db"), secure_cookie=False, metrics_token="m-token")
    c = TestClient(app, base_url="http://localhost")
    text = c.get("/metrics", headers={"Authorization": "Bearer m-token"}).text
    assert 'event_type="rf.band_power"' in text and "rf.sweep" not in text


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_rows_quiet_reading_and_notes_of_the_meter():
    script = (ROOT / "apps/api/signalweave_api/static/sweep.js").read_text() + '''
const row = (band, age_s, points, more) => ({ node: "n", sensor: "s", band, age_s, points, band_count: 3, flags: [],
  simulated: false, ...more });
const t = (s) => `2026-01-05T12:00:${String(s).padStart(2, "0")}Z`;
const data = { until: t(59), rows: [row("a", 1, [[t(50), -60], [t(54), -40], [t(58), -55]]),
  row("b", 90, [[t(1), -20]], { flags: ["overflow"] })] };
const peaks = {}, seen = {};
sweepKeep(data, seen);
const kept = sweepKeep({ until: "2026-01-05T12:20:59Z", rows: [] }, seen).rows.map((r) => [r.band, r.age_s]);
const other = ["x", "y", "z"].map((b) => row(b, 1, [[t(59), -50]]));
const renamed = sweepKeep({ until: "2026-01-05T12:21:00Z", rows: other }, seen);
const rows = sweepRows(data, peaks, { "n s a": -70, "n s b": -70 }, "");
console.log(JSON.stringify([rows.map((r) => [r.power, r.stale, r.peak, r.above]), sweepQuietOf(data), sweepNotes(rows),
  sweepRows(data, {}, {}, t(56)).map((r) => r.peak), sweepNotes([]), kept, renamed.rows.map((r) => r.band)]));'''
    ran = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    rows, quiet, notes, after_clear, nothing, kept, renamed = json.loads(ran.stdout)
    assert rows == [[-55, False, -40, 15], [-20, True, -20, None]]  # an old level is compared with nothing
    assert quiet == {"n s a": -55}  # the middle one, of current bands only
    assert "1 of 3" in notes[0] and "doubtful" in " ".join(notes)
    assert after_clear == [-55, None]
    assert "NOTHING IS BEING SEARCHED" in nothing[0]
    assert kept == [["a", 1201], ["b", 1290]]  # a silent radio stays, as silent, not vanished
    assert renamed == ["x", "y", "z"]  # all that is asked for is read: the old names were another setting


def test_a_short_usual_period_does_not_starve_the_sweep():
    a = radio()
    a.config["period_s"] = 1
    kinds = [what(poll(a, n * 2.0)) for n in range(6)]
    assert kinds == [USUAL, SEARCHED, USUAL, SEARCHED, USUAL, SEARCHED]


def test_a_moving_gain_without_a_usual_one_is_ignored_and_the_radio_still_starts():
    a = SpectrumAdapter("s", "n", {"source": "synthetic", "mobile": {"gain_db": 30, "period_s": 5}})
    a.set_moving(True)
    assert a._now_set("gain_db") is None and a._now_set("period_s") == 5


def test_a_first_failure_is_retried_at_once_with_a_sweep_table():
    source = Recording(dead=915e6)
    a = radio(source, for_s=1)
    a._open = lambda: source
    with pytest.raises(OSError):
        poll(a, 0)
    with pytest.raises(OSError):
        poll(a, 2)  # past the sweep, well before the usual period


def test_a_sweep_that_reads_nothing_says_nothing_of_the_sensors_health():
    source = Recording()
    a = SpectrumAdapter("s", "n", {**CONFIG, "sweep": {"gain_db": 30, "bands": [
        {"name": "gone", "center_hz": 2.4e9, "sample_rate": 2e6}]}}, source=source)
    a._clock = lambda: a.seconds
    a.seconds = 0.0
    a.start()
    a._open = lambda: source  # another gain opens the radio again
    assert what(poll(a, 0)) == USUAL
    source.dead = 2.4e9 + 250e3  # only where the sweep tunes: an eighth above
    for n in range(1, 40):
        events = poll(a, n * 2.0)
        assert what(events) in (set(), USUAL) and a.ready


def test_a_slow_sweep_does_not_hold_back_the_usual_rounds():
    a = radio(period_s=1000)
    a.config["period_s"] = 60
    usual = [n for n in range(0, 301, 10) if what(poll(a, float(n))) == USUAL]
    assert usual == [0, 60, 120, 180, 240, 300]


def test_what_a_sweep_reads_is_no_recovery_while_a_usual_band_fails():
    source = Recording()
    a = radio(source)
    a._open = lambda: source
    assert what(poll(a, 0)) == USUAL
    source.dead = 915e6  # the usual band only: the sweep tunes elsewhere
    assert what(poll(a, 1)) == SEARCHED and not a.fault_pending
    with pytest.raises(OSError):
        poll(a, 61)
    with pytest.raises(OSError):
        poll(a, 62)  # the first failure is retried at once
    assert what(poll(a, 63)) == SEARCHED and a.fault_pending
    source.dead = 0.0
    assert what(poll(a, 123)) == USUAL and not a.fault_pending
