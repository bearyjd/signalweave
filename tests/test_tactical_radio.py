"""Synthetic adapter replay with no hardware dependencies."""
import json
import subprocess
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path

from signalweave_events import parse_ts

SCRIPT = Path(__file__).parents[1] / "scripts" / "tactical_radio.py"


def test_eight_hour_adapter_rehearsal(tmp_path):
    def run(name):
        return subprocess.run([sys.executable, str(SCRIPT), "--out", name], cwd=tmp_path,
                              capture_output=True, text=True)

    first = run("first")
    assert first.returncode == 0, first.stderr
    assert "Hardware untested" in first.stdout
    path = tmp_path / "first/report.json"
    content = path.read_bytes()
    report = json.loads(content)
    assert report["provenance"] == {"synthetic": True} and report["hardware_tested"] is False
    assert parse_ts(report["until_utc"]) - parse_ts(report["start_utc"]) == timedelta(hours=8)
    assert report["cadence_seconds"] == 60
    assert report["peak_queued"] == 64 and report["peak_poll"] == 16
    assert report["home_readings"] == 480
    assert report["drops_by_reason"] == {"stale": 8, "future": 8, "restart": 8, "queue_full": 48}
    assert report["dropped"] == 72
    assert report["offered"] == 129 * 8
    assert report["diagnostics"] == 24
    assert report["rejected"] == 8
    assert report["readings"] == 116 * 8
    assert report["recoveries"] == 56
    rows = report["interruptions"]
    assert Counter(r["reason"] for r in rows) == dict.fromkeys(
        ["overflow", "uncalibrated", "rate_suspect", "stale", "future", "queue_full", "invalid_input", "restart"], 8)
    assert all(row["usable"] == (64 if row["reason"] == "queue_full" else 0) for row in rows)
    assert b"power_dbm" not in content and b"occupancy" not in content
    assert run("first").returncode != 0 and path.read_bytes() == content
    assert run("second").returncode == 0
    assert (tmp_path / "second/report.json").read_bytes() == content
