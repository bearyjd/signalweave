"""Score the frozen M1 replay against independent fixture expectations. No field inputs."""
import argparse
import json
from collections import Counter
from pathlib import Path

REPORTS = {"mark-320": ("mark", 320), "mark-530": ("mark", 530), "phone-warning": ("travel", 540)}
REASONS = ["phone_reported_travel", "owner_marks_in_separate_segments"]
MARKS = {key for key, (kind, _) in REPORTS.items() if kind == "mark"}


def score(trips):
    if set(trips) != {"journey", "control"} or any(
            t["provenance"]["synthetic"] is not True for t in trips.values()):
        raise ValueError("expected synthetic pair")

    marked, quiet = trips["journey"], trips["control"]
    review, control = marked["review"], quiet["review"]
    missed = int(review["urgency"] != "review" or Counter(review["reasons"]) != Counter(REASONS))
    false = int(control["urgency"] != "routine" or bool(control["reasons"]))

    observed = {key: (r["kind"], r["at"]) for key, r in review["observations"].items()}
    unmatched = sum(observed.get(key) != expected for key, expected in REPORTS.items())
    extras = len(observed.keys() - REPORTS.keys()) + len(control["observations"])

    evidence = marked["evidence"]
    cameras = sum(evidence.get(k, {}).get("camera") == "missing" for k in MARKS)
    audio = sum(evidence.get(k, {}).get("audio") == "disabled" for k in MARKS)
    evidence_ok = set(evidence) == MARKS and not quiet["evidence"] and cameras == audio == len(MARKS)

    # The home gate and the traveler's return home are separate events.
    gate_matches = sum(t["home"] == ["2026-12-29T14:05:20Z"] for t in trips.values())
    return {
        "provenance": {"synthetic": True},
        "passed": not (missed or false or unmatched or extras) and evidence_ok and gate_matches == len(trips),
        "false_reviews": {"count": false, "control_journeys": 1},
        "missed_reviews": {"count": missed, "marked_journeys": 1},
        "reports": {"unmatched": unmatched, "unexpected": extras, "expected": len(REPORTS)},
        "home_gate": {"matched_trips": gate_matches, "expected_trips": len(trips)},
        "evidence": {"expected_marks": len(MARKS), "camera_missing": cameras, "audio_disabled": audio,
                     "matches_fixture": evidence_ok},
        "false_alerts_per_covered_home_hour": None,
        "duplicate_review_emissions": None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("review", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        result = score(json.loads(args.review.read_text(encoding="utf-8")))
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        parser.error("invalid synthetic journey pair")
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, indent=2, sort_keys=True)
        output.write("\n")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
