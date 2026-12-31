"""The M6 scorecard checks outcomes independently of the replay generator."""
import json
import subprocess
import sys
from pathlib import Path

import pytest
from signalweave_sim.journey import demo

SCRIPT = Path(__file__).parents[1] / "scripts" / "tactical_scorecard.py"


@pytest.fixture
def run(tmp_path):
    def invoke(trips, code):
        source, target = tmp_path / "review.json", tmp_path / "scorecard.json"
        source.write_text(json.dumps(trips))
        result = subprocess.run([sys.executable, str(SCRIPT), source, target], capture_output=True)
        assert result.returncode == code, result.stderr
        assert b"fixture-private" not in result.stdout + result.stderr
        if code == 2:
            assert not target.exists()
            return
        assert b"fixture-private" not in target.read_bytes()
        return json.loads(target.read_text())
    return invoke


def test_expected_results_and_unknown_denominators(run):
    card = run(demo(), 0)
    assert card["passed"] and card["provenance"] == {"synthetic": True}
    assert card["false_reviews"] == {"count": 0, "control_journeys": 1}
    assert card["missed_reviews"] == {"count": 0, "marked_journeys": 1}
    assert card["reports"] == {"unmatched": 0, "unexpected": 0, "expected": 3}
    assert card["home_gate"] == {"matched_trips": 2, "expected_trips": 2}
    assert card["evidence"] == {"expected_marks": 2, "camera_missing": 2, "audio_disabled": 2,
                                "matches_fixture": True}
    assert card["false_alerts_per_covered_home_hour"] is None
    assert card["duplicate_review_emissions"] is None


@pytest.mark.parametrize(("field", "metric", "key", "expected"), [
    ("false", "false_reviews", "count", 1),
    ("reason", "missed_reviews", "count", 1),
    ("late", "reports", "unmatched", 1),
    ("lost", "reports", "unmatched", 1),
    ("extra", "reports", "unexpected", 1),
    ("gate", "home_gate", "matched_trips", 1),
    ("missing", "evidence", "matches_fixture", False),
])
def test_regression_writes_failing_scorecard(run, field, metric, key, expected):
    trips = demo()
    review = trips["journey"]["review"]
    reports = review["observations"]
    if field == "false":
        trips["control"]["review"]["urgency"] = "review"
    elif field == "reason":
        review["reasons"].append(review["reasons"][0])
    elif field == "late":
        reports["phone-warning"]["at"] = 550
    elif field == "lost":
        del reports["mark-320"]
    elif field == "extra":
        reports["fixture-private"] = reports["phone-warning"]
    elif field == "gate":
        trips["control"]["home"] = []
    elif field == "missing":
        del trips["journey"]["evidence"]["mark-530"]
    card = run(trips, 1)
    assert not card["passed"] and card[metric][key] == expected


def test_reject_non_synthetic_control(run):
    trips = demo()
    trips["control"]["provenance"]["synthetic"] = "fixture-private"
    run(trips, 2)
