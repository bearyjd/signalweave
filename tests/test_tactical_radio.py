"""Synthetic adapter replay with no hardware dependencies."""
import json
import runpy
import subprocess
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path

from signalweave_events import format_ts, parse_ts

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
    availability = report["summary_availability"]
    assert availability["home"] == {"expected_slots": 480, "usable_slots": 480, "missing_slots": 0,
                                    "longest_gap_slots": 0, "missing_intervals": []}
    mobile = availability["pico"]
    assert mobile["expected_slots"] == 480
    assert mobile["usable_slots"] == 424 and mobile["missing_slots"] == 56
    assert mobile["longest_gap_slots"] == 2
    # The burst loses offers, but still supplies a usable slot. Adjacent misses retain both causes.
    expected = []
    for hour in range(8):
        for minute, causes in [(5, ["overflow"]), (15, ["rate_suspect"]), (25, ["uncalibrated"]),
                               (35, ["stale", "future"]), (40, ["invalid_input"]), (50, ["restart"])]:
            start = parse_ts(report["start_utc"]) + timedelta(hours=hour, minutes=minute)
            end = start + timedelta(minutes=len(causes))
            expected.append({"since": format_ts(start), "until_exclusive": format_ts(end),
                             "slot_causes": causes})
    assert mobile["missing_intervals"] == expected
    rows = report["interruptions"]
    assert Counter(r["reason"] for r in rows) == dict.fromkeys(
        ["overflow", "uncalibrated", "rate_suspect", "stale", "future", "queue_full", "invalid_input", "restart"], 8)
    assert all(row["usable"] == (64 if row["reason"] == "queue_full" else 0) for row in rows)
    assert b"power_dbm" not in content and b"occupancy" not in content
    assert run("first").returncode != 0 and path.read_bytes() == content
    assert run("second").returncode == 0
    assert (tmp_path / "second/report.json").read_bytes() == content


def test_silent_slots_at_replay_boundaries():
    radio = runpy.run_path(str(SCRIPT))
    start = radio["START"]
    minute = timedelta(minutes=1)
    report = radio["availability"](start, 4, {start + minute}, {})
    assert report["usable_slots"] == 1 and report["missing_slots"] == 3
    assert report["missing_intervals"] == [
        {"since": format_ts(start), "until_exclusive": format_ts(start + minute), "slot_causes": ["no_summary"]},
        {"since": format_ts(start + 2 * minute), "until_exclusive": format_ts(start + 4 * minute),
         "slot_causes": ["no_summary", "no_summary"]},
    ]
