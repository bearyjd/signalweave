"""Synthetic Multi-INT fusion pipeline: scenario, analytics, artifacts and CI workflow."""
import copy
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_analytics.fusion import bearing_deg, correlate, coverage_report, haversine_m, seen_again
from signalweave_events import make_event
from signalweave_sim.multi_int import (
    IDENTIFIER_EVENT_COUNT,
    RAW_IDENTIFIER_VALUES,
    SELECTOR_KINDS,
    run_multi_int,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "multi_int_fusion.py"
T0 = datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc)
_n = [0]


def _id():
    _n[0] += 1
    return f"ev-{_n[0]:08d}"


def ev(event_type, when, metadata, *, event_id=None, sensor="sensor-1", node="node-1", zone=None,
       synthetic=True, privacy_class="operational", adapter="test-adapter", quality_flags=None):
    return make_event(
        sensor_id=sensor, node_id=node, event_type=event_type, when=when, adapter=adapter,
        synthetic=synthetic, privacy_class=privacy_class, zone=zone, metadata=metadata,
        quality_flags=quality_flags, event_id=event_id or _id(),
    ).to_dict()


def gps(when, lat, lon, node="node-1", event_id=None):
    return ev("gps.fix", when, {"fix": "3d", "lat": lat, "lon": lon}, node=node, event_id=event_id)


def nofix(when, node="node-1", event_id=None):
    return ev("gps.fix", when, {"fix": "none"}, node=node, quality_flags=["no_fix"], event_id=event_id)


def person(when, upper, lower, *, node="node-1", zone="street", track="t1", direction="left",
           event_id=None):
    return ev("vision.person.detected", when,
              {"track_id": track, "upper_color": upper, "lower_color": lower, "direction": direction},
              node=node, zone=zone, privacy_class="sensitive", adapter="sim-vision", event_id=event_id)


def enrolled(when, ref, present, withdrawn=False, node="node-1", event_id=None):
    metadata = {"enrollment_ref": ref, "present": present}
    if withdrawn:
        metadata["withdrawn"] = True
    return ev("presence.enrolled_device", when, metadata, node=node,
              privacy_class="sensitive", event_id=event_id)


def test_distance_and_direction_are_measured_from_coordinates():
    assert haversine_m((40.0, -75.0), (40.0, -75.0)) == 0.0
    one_degree_north = haversine_m((40.0, -75.0), (41.0, -75.0))
    assert 111_000 < one_degree_north < 111_500
    assert round(bearing_deg((40.0, -75.0), (41.0, -75.0)), 3) == 0.0
    assert 85 < bearing_deg((40.0, -75.0), (40.0, -74.0)) < 95
    south_west = bearing_deg((40.0, -75.0), (39.0, -76.0))
    assert 210 < south_west < 225


def test_scenario_runs_through_edge_spool_and_core_in_both_profiles():
    lab = run_multi_int("lab")
    production = run_multi_int("production")
    for run in (lab, production):
        assert all(outcome == "accepted" for outcome in run.ingest_outcomes)
        assert all(e["provenance"]["synthetic"] is True for e in run.events)
        assert all(node.status()["backlog"] == 0 for node in run.nodes.values())

    lab_ids = [e for e in lab.events if e["event_type"] == "wireless.identifier_observed"]
    assert len(lab_ids) == IDENTIFIER_EVENT_COUNT == 15
    assert lab.privacy_dropped == {}
    assert sum(1 for e in lab.enqueued
               if e["event_type"] == "wireless.identifier_observed") == IDENTIFIER_EVENT_COUNT
    assert {e["metadata"]["kind"] for e in lab_ids} == set(SELECTOR_KINDS)
    assert all(e["privacy_class"] == "identifier" and e["stage"] == "raw"
               and e["retention_category"] == "ephemeral" for e in lab_ids)
    lab_text = json.dumps(lab.events) + json.dumps(lab.enqueued)
    assert all(value in lab_text for value in RAW_IDENTIFIER_VALUES)

    assert not [e for e in production.events if e["event_type"] == "wireless.identifier_observed"]
    assert all(e["privacy_class"] != "identifier" for e in production.events)
    assert production.privacy_dropped == {"identifier_blocked": IDENTIFIER_EVENT_COUNT}
    assert not [e for e in production.enqueued
                if e["event_type"] == "wireless.identifier_observed"]
    assert not [e for e in production.enqueued if e["privacy_class"] == "identifier"]
    drops = [e for e in production.events if e["event_type"] == "audit.privacy_drop"]
    assert len(drops) == IDENTIFIER_EVENT_COUNT
    assert all(e["metadata"]["reason"] == "identifier_blocked"
               and e["metadata"]["dropped_event_type"] == "wireless.identifier_observed"
               and len(e["metadata"]["dropped_event_id"]) == 32 for e in drops)
    for text in (json.dumps(production.enqueued), json.dumps(production.events),
                 json.dumps(production.transport_payloads), "\n".join(production.logs)):
        assert not any(value in text for value in RAW_IDENTIFIER_VALUES)


def test_seen_again_patterns_report_lineage_gaps_and_uncertainty():
    lab = run_multi_int("lab")
    fusion = correlate(lab.events)
    assert fusion["provenance"]["synthetic"] is True
    patterns = {(p["kind"], p["label"]): p for p in fusion["patterns"]}
    assert ("appearance", "blue upper, black lower") in patterns
    blue = patterns[("appearance", "blue upper, black lower")]
    assert blue["observation_count"] == 5
    assert any(link["ambiguous"] for link in blue["links"])
    assert any(link["locations_available"] and link["distance_m"] is not None
               and link["direction"] is not None for link in blue["links"])
    assert any(not link["locations_available"] and link["distance_m"] is None
               and link["direction"] is None for link in blue["links"])
    assert any("not an identity" in obs["lineage"][0]["adapter"] or obs["lineage"][0]["synthetic"]
               for obs in blue["observations"])
    assert all(obs["lineage"] and all(item["event_id"] for item in obs["lineage"])
               for obs in blue["observations"])

    # A copied report with a different event id must not corroborate itself.
    assert not any("yellow" in p["label"] for p in fusion["patterns"])
    # Missing GPS location on the terrace produces a link without distance or direction.
    green = patterns[("appearance", "green upper, white lower")]
    assert green["observation_count"] == 2
    assert all(obs["location"] is None for obs in green["observations"])
    assert all(not link["locations_available"] and link["distance_m"] is None
               and link["direction"] is None for link in green["links"])

    # Enrolled history and lab selectors stay separate from appearance observations.
    phone = patterns[("enrolled", "enrolled reference phone")]
    assert phone["observation_count"] == 2
    assert not any("keyfob" in p["label"] for p in fusion["patterns"])
    wifi = patterns[("selector", "wifi_mac selector")]
    tpms = patterns[("selector", "tpms_id selector")]
    assert wifi["key"] == {"kind": "wifi_mac", "value": SELECTOR_KINDS["wifi_mac"]}
    assert wifi["observation_count"] == 2 and tpms["observation_count"] == 2
    assert "not attributed to a person or vehicle" in wifi["claim"]
    for kind in ("suci", "guti", "tmsi"):
        found = patterns[("selector", f"{kind} selector")]
        assert found["key"] == {"kind": kind, "value": SELECTOR_KINDS[kind]}
        assert found["observation_count"] == 2
    assert fusion["macro"]["patterns_by_kind"] == {"appearance": 2, "enrolled": 1, "selector": 6}
    assert fusion["macro"]["selector_observations"] == IDENTIFIER_EVENT_COUNT
    assert fusion["macro"]["person_episodes"] == 8

    coverage = fusion["coverage"]
    assert coverage["nodes"]["home-01"]["gaps"] == []
    assert "terrace-01" not in coverage["nodes"]
    mobile_gaps = coverage["nodes"]["mobile-01"]["gaps"]
    assert len(mobile_gaps) == 1
    gap = mobile_gaps[0]
    assert gap["reason"] == "no_fix" and gap["seconds"] == 1440.0
    assert gap["start"] == "2026-12-30T08:18:00Z" and gap["end"] == "2026-12-30T08:42:00Z"
    golden_gap_events = gap["event_ids"]
    assert len(golden_gap_events) >= 3
    states = {change["state"] for change in coverage["changes"] if change["node_id"] == "mobile-01"}
    assert {"covered", "no_fix"} <= states

    tactical = fusion["tactical"]
    assert tactical["question"] == "Was I followed today?"
    assert "cannot establish that anyone followed you" in tactical["answer"]
    assert any("links without available locations" in f["text"]
               and "no established direction" in f["text"] for f in tactical["findings"])
    assert any("mobile-01" in text and "no fix" in text for text in tactical["gaps"])
    assert "observations may be missing" in " ".join(tactical["uncertainty"]).lower()
    assert set(gap["event_ids"]) <= set(tactical["citations"])
    assert blue["observations"][0]["event_ids"][0] in tactical["citations"]
    assert tactical["alternative_explanations"]

    production = correlate(run_multi_int("production").events)
    assert production["macro"]["patterns_by_kind"] == {"appearance": 2, "enrolled": 1, "selector": 0}
    assert production["macro"]["selector_observations"] == 0
    assert not any(p["kind"] == "selector" for p in production["patterns"])
    assert not any(value in json.dumps(production) for value in RAW_IDENTIFIER_VALUES)


def test_fusion_handles_insufficient_evidence_ambiguous_links_and_missing_fixes():
    empty = correlate([])
    assert empty["window"] is None and empty["patterns"] == []
    assert empty["macro"]["events"] == 0
    assert empty["tactical"]["answer"].startswith("No recurring observation was found")
    assert empty["tactical"]["uncertainty"] and empty["tactical"]["findings"] == []
    assert empty["provenance"]["synthetic"] is False

    one = person(T0, "blue", "black", track="solo")
    copy_one = copy.deepcopy(one)
    copy_one["event_id"] = "ev-copy-000001"
    assert seen_again([one]) == []
    assert seen_again([one, copy_one]) == []  # copies of one report do not corroborate
    assert correlate([one, copy_one])["tactical"]["answer"].startswith("No recurring observation")

    first = person(T0, "blue", "black", track="a", zone="plaza")
    second = person(T0 + timedelta(seconds=30), "blue", "black", track="b", zone="plaza",
                    direction="unknown")
    patterns = seen_again([first, second])
    assert len(patterns) == 1
    assert patterns[0]["observation_count"] == 2
    assert patterns[0]["links"][0]["ambiguous"] is True
    assert patterns[0]["links"][0]["distance_m"] is None
    assert patterns[0]["links"][0]["direction"] is None
    evidence = correlate([second, first])
    assert evidence["tactical"]["findings"][0]["citations"] == sorted(
        [first["event_id"], second["event_id"]])
    assert evidence["tactical"]["findings"][0]["text"].count("link(s)") == 1

    events = [
        gps(T0, 40.0, -75.0, event_id="gps-00000001"),
        nofix(T0 + timedelta(minutes=1), event_id="gps-00000002"),
        gps(T0 + timedelta(minutes=5), 40.0, -75.0, event_id="gps-00000003"),
        gps(T0, 41.0, -74.0, node="node-2", event_id="gps-00000004"),
        gps(T0 + timedelta(minutes=4), 41.0, -74.0, node="node-2", event_id="gps-00000005"),
    ]
    report = coverage_report(events)
    assert report["nodes"]["node-1"]["gaps"][0]["reason"] == "no_fix"
    assert report["nodes"]["node-1"]["gaps"][0]["seconds"] == 300.0
    assert report["nodes"]["node-2"]["gaps"][0]["reason"] == "missing_fix"
    assert report["nodes"]["node-2"]["gaps"][0]["seconds"] == 240.0
    assert report == coverage_report(events[::-1])


def test_withdrawal_clears_enrolled_history_and_duplicate_copy_does_not_corroborate():
    events = [
        enrolled(T0, "ears", True, event_id="en-00000001"),
        enrolled(T0 + timedelta(minutes=1), "ears", False, event_id="en-00000002"),
        enrolled(T0 + timedelta(minutes=4), "ears", True, event_id="en-00000003"),
        enrolled(T0 + timedelta(minutes=5), "ears", False, event_id="en-00000004"),
    ]
    patterns = seen_again(events)
    assert len(patterns) == 1 and patterns[0]["kind"] == "enrolled"
    assert patterns[0]["observation_count"] == 2
    withdrawn = events + [enrolled(T0 + timedelta(minutes=6), "ears", False, withdrawn=True,
                                   event_id="en-00000005")]
    assert seen_again(withdrawn) == []

    duplicate = person(T0, "red", "white", track="r", event_id="dup-00000001")
    duplicate_again = copy.deepcopy(duplicate)
    duplicate_again["event_id"] = "dup-00000002"
    assert seen_again([duplicate, duplicate_again]) == []


def test_script_artifacts_are_deterministic_checksummed_and_redacted(tmp_path):
    def run(*args):
        return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=tmp_path,
                              capture_output=True, text=True)

    first = tmp_path / "first"
    second = tmp_path / "second"
    assert run("--out", first).returncode == 0
    assert run("--out", second).returncode == 0
    for name in ("lab/events.jsonl", "lab/fusion.json", "lab/review.html",
                 "production/events.jsonl", "production/fusion.json", "production/review.html",
                 "summary.json", "MANIFEST.sha256"):
        assert (first / name).read_bytes() == (second / name).read_bytes()
    for profile in ("lab", "production"):
        rows = (first / profile / "events.jsonl").read_text().splitlines()
        health = [e["metadata"] for e in map(json.loads, rows) if e["event_type"] == "sensor.health"]
        assert health and all("state" in m and "poll_ms" not in m for m in health)
    assert run("--verify", first).returncode == 0
    output = run("--verify", first).stdout
    assert "Checksums match" in output and "no raw identifiers" in output

    summary = json.loads((first / "summary.json").read_text())
    assert summary["provenance"]["synthetic"] is True
    assert all(summary["verification"].values())
    production_text = "".join((first / name).read_text()
                              for name in ("production/events.jsonl", "production/fusion.json",
                                           "production/review.html", "summary.json",
                                           "MANIFEST.sha256"))
    assert not any(value in production_text for value in RAW_IDENTIFIER_VALUES)
    lab_fusion = json.loads((first / "lab" / "fusion.json").read_text())
    assert any(p["kind"] == "selector" for p in lab_fusion["patterns"])
    assert "Multi-INT fusion review" in (first / "production" / "review.html").read_text()

    original = (first / "production" / "fusion.json").read_bytes()
    assert run("--out", first).returncode != 0
    assert (first / "production" / "fusion.json").read_bytes() == original
    (first / "production" / "fusion.json").write_text("changed\n")
    assert run("--verify", first).returncode != 0


def test_workflow_is_pinned_and_uses_synthetic_data_only():
    workflow = (ROOT / ".github" / "workflows" / "multi-int-fusion.yml").read_text()
    assert "multi_int_fusion.py --out" in workflow
    assert "multi_int_fusion.py --verify" in workflow
    assert "tests/test_multi_int_fusion.py" in workflow
    assert "dashboard_states.py fusion" in workflow
    assert "upload-artifact@" in workflow
    assert "secrets." not in workflow and "signalweave-plugin" not in workflow
    for line in workflow.splitlines():
        if "uses:" in line:
            ref = line.split("uses:", 1)[1].split("#", 1)[0].strip()
            assert ref.startswith("./") or len(ref.rsplit("@", 1)[-1]) == 40


def test_wireless_v1_contract():
    from signalweave_events import validate_event
    from signalweave_events.privacy import WIRELESS_KINDS, permitted

    samples = {e["metadata"]["kind"]: e for e in run_multi_int().events
               if e["event_type"] == "wireless.identifier_observed"}
    assert samples.keys() == WIRELESS_KINDS
    for kind, event in samples.items():
        key = "mac" if kind.endswith("_mac") else kind
        for optional in ({}, {"rssi_dbm": -70}):
            meta = {"kind": kind, key: SELECTOR_KINDS[kind], **optional}
            sample = dict(event, metadata=meta)
            assert not validate_event(sample)
            assert permitted(sample, "lab") is None
            assert permitted(sample, "production") == "identifier_blocked"
            assert permitted(dict(sample, privacy_class="public"), "production") == "identifier_blocked"
            assert validate_event(dict(sample, provenance={}))
            assert permitted(dict(sample, stage="derived"), "lab") == "identifier_blocked"
            assert permitted(dict(sample, retention_category="standard"), "lab") == "identifier_blocked"
            for bad in ({"kind": kind}, {**meta, key: "invalid"}, {**meta, "kind": "unsupported"},
                        {**meta, "rssi_dbm": "weak"}, {**meta, "imei" if key != "imei" else "mac": "extra"}):
                assert permitted(dict(sample, metadata=bad), "lab") == "unregistered_metadata"


def test_bounded_association_history():
    lab = run_multi_int().events

    def person_report(events):
        return next(e for e in correlate(events)["associations"]["estimates"] if e["kind"] == "person")

    reports = correlate(lab)["associations"]["estimates"]
    assert {r["kind"] for r in reports} == {"person", "vehicle"}
    for r in reports:
        first, last = r["history"]
        assert r["prior"] < first["probability"] < last["probability"] < 1
        assert last["sources"] and last["fixes"]
        assert r["sensitivity"][0] < r["probability"] < r["sensitivity"][1]
    assert person_report(lab + lab) == person_report(lab)
    missing = person_report([e for e in lab if e["event_type"] != "gps.fix"])
    assert missing["probability"] == missing["prior"]
    assert missing["uncertainty_range"][1] > missing["sensitivity"][1]
    partial = correlate([e for e in lab if e["metadata"].get("kind") != "imsi"])["associations"]
    assert partial["incomplete"] and all(e["kind"] != "person" for e in partial["estimates"])
    changed = copy.deepcopy(lab)
    for e in changed:
        if e["metadata"].get("track_id") == "t2":
            e["metadata"]["upper_color"] = "red"
    first, last = person_report(changed)["history"]
    assert last["probability"] < first["probability"]
    assert not correlate(run_multi_int("production").events)["associations"]["estimates"]


@pytest.mark.parametrize("kind", ["suci", "guti", "tmsi"])
def test_new_cellular_selector_kinds_pair_with_mac_for_person_association(kind):
    lab = run_multi_int().events

    def person_estimate(events):
        return next(e for e in correlate(events)["associations"]["estimates"] if e["kind"] == "person")

    baseline = person_estimate(lab)
    rows = []
    for event in lab:
        metadata = event.get("metadata", {})
        if metadata.get("kind") == "imsi":
            replacement = {"kind": kind, kind: SELECTOR_KINDS[kind]}
            if "rssi_dbm" in metadata:
                replacement["rssi_dbm"] = metadata["rssi_dbm"]
            rows.append({**event, "event_id": _id(), "metadata": replacement})
        else:
            rows.append(event)
    replaced = person_estimate(rows)
    assert replaced["probability"] == baseline["probability"]
    assert replaced["history"][-1]["sources"]


def test_association_resists_ambiguous_frames_gaps_and_conflicts():
    events = run_multi_int().events

    def steps(rows):
        estimates = correlate(rows)["associations"]["estimates"]
        return next(r["history"] for r in estimates if r["kind"] == "person")

    frame = next(e for e in events if e["metadata"].get("track_id") == "t2")
    second = dict(frame, event_id=_id(), metadata={**frame["metadata"], "track_id": "other"})
    history = steps(events + [second])
    assert history[2]["probability"] == history[1]["probability"]
    assert history[2]["log_odds_delta"] == 0
    mac = next(e for e in events if e["timestamp"] == frame["timestamp"]
               and e["metadata"].get("kind") == "wifi_mac")
    distant = dict(mac, node_id="home-01", sensor_id="remote", event_id=_id())
    first, last = steps(events + [distant])
    assert last["probability"] < first["probability"]
    assert last["reason"] == "simultaneous distant report"
    gap = [e for e in events if not (e["event_type"] == "gps.fix" and e["timestamp"] == frame["timestamp"])]
    assert steps(gap)[1]["log_odds_delta"] == 0
    assert not correlate(events + [gps(T0 + timedelta(days=32), 40, -75)])["associations"]["estimates"]
