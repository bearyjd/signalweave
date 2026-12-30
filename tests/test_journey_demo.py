import io
import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from signalweave_events import format_ts, make_event
from signalweave_sim.journey import MAX_BYTES, MAX_LINE, MAX_ROWS, START, replay

DEMO = Path(__file__).parents[1] / "scripts" / "journey_demo.py"


def test_demo_and_manifest(tmp_path):
    def run(*args):
        return subprocess.run([sys.executable, str(DEMO), *args], cwd=tmp_path, capture_output=True, text=True)

    folder = tmp_path / "results"
    assert run("--out", folder).returncode == 0
    assert run("--verify", folder).returncode == 0
    assert "Owner marked an incident" in (folder / "index.html").read_text()
    events = folder / "sensor-events.jsonl"
    assert json.loads(run("--replay", events, "--dry-run").stdout)["accepted"] == 129
    assert json.loads(run("--replay", events).stdout)["equipment_episodes"] == 2
    (folder / "review.json").write_text("changed")
    assert run("--verify", folder).returncode != 0
    assert run("--out", folder).returncode != 0
    assert (folder / "review.json").read_text() == "changed"


def test_projection(caplog, capsys):
    item = make_event(sensor_id="gps", node_id="node", adapter="test", event_type="gps.fix", when=START,
                      synthetic=True, metadata={"fix": "3d"}).to_dict()
    secret = "00:11:22:33:44:55"
    records = [
        item, item, {**item, "metadata": {"fix": "2d"}},
        {**item, "timestamp": format_ts(START - timedelta(hours=72))},
        {**item, "timestamp": format_ts(START + timedelta(seconds=1))},
        {**item, "metadata": {"fix": "3d", "lat": 0}},
        {**item, "metadata": {"fix": "3d", "mac": secret}},
        {**item, "metadata": {"fix": "3d", "other": [{"ble_addr": secret}]}},
        {**item, "provenance": {**item["provenance"], "synthetic": False}},
    ]
    data = b"\n".join(json.dumps(r).encode() for r in records) + b'\n{"k":0,"k":1}\n\xff\n' + b"x" * (MAX_LINE + 1)
    result = replay(io.BytesIO(data), now=START)
    assert result == dict(accepted=1, duplicate=1, expired=1, rejected=9, equipment_episodes=0)
    assert secret not in caplog.text + str(capsys.readouterr()) + str(result)


def test_import_bounds():
    for data in (b"x" * (MAX_BYTES + 1), b"{}\n" * (MAX_ROWS + 1)):
        with pytest.raises(ValueError, match="batch limit"):
            replay(io.BytesIO(data), now=START)


def test_interrupted_mark_is_atomic(tmp_path):
    import sqlite3

    from signalweave_analytics.journey import Journey
    from signalweave_sim.journey import checkpoint, open_journal, restore

    path = tmp_path / "journal.db"
    trip = Journey()
    journal = open_journal(path)
    trip.control(0, "start")
    checkpoint(journal, trip)
    journal.execute("CREATE TRIGGER fail BEFORE INSERT ON checkpoint BEGIN SELECT RAISE(ABORT, 'full'); END")
    trip.control(20, "pause")
    trip.report("button", 21, "mark")
    with pytest.raises(sqlite3.IntegrityError):
        checkpoint(journal, trip, "button")
    journal.close()
    journal = open_journal(path)
    previous = restore(journal)
    assert previous.started and not previous.paused and not previous.reports
    journal.execute("DROP TRIGGER fail")
    checkpoint(journal, trip, "button")
    checkpoint(journal, trip, "button")
    restored = restore(journal)
    assert restored.paused and list(restored.reports) == ["button"]
    journal.close()


def test_benchmark(tmp_path):
    raw = subprocess.check_output([sys.executable, str(DEMO), "--benchmark"], cwd=tmp_path)
    result = json.loads(raw)
    assert result["provenance"]["synthetic"] and result["marks"] == 100
    times = result["latency_ms"]
    assert 0 <= times["p50"] <= times["p95"] <= times["p99"] <= times["p100"] <= result["elapsed_ms"]


def test_unassigned_report_persists_separately(tmp_path):
    from signalweave_analytics.journey import Journey
    from signalweave_sim.journey import checkpoint, open_journal, restore

    journal = open_journal(tmp_path / "journal.db")
    trip = Journey()
    trip.control(0, "start")
    trip.control(10, "end")
    trip.report("next", 12, "mark")
    checkpoint(journal, trip, "next")
    recovered = restore(journal)
    assert not recovered.reports and "next" in recovered.unassigned
    journal.close()


def test_offline_tactical_matches_dashboard_fixture(tmp_path):
    page = tmp_path / "Tactical.html"
    command = [sys.executable, str(DEMO), "--tactical", str(page)]
    subprocess.run(command, cwd=tmp_path, check=True)
    body = page.read_text(encoding="utf-8")
    data = json.loads(body.split('id="fixture">')[1].split("</script>")[0])
    static = DEMO.parents[1] / "apps/api/signalweave_api/static"
    assert data == json.loads((static / "tactical.json").read_text())
    assert all(trip["provenance"]["synthetic"] is True for trip in data.values())
    assert "<script src=" not in body and 'rel="stylesheet"' not in body
    assert subprocess.run(command, cwd=tmp_path, capture_output=True).returncode != 0
    assert page.read_text(encoding="utf-8") == body
