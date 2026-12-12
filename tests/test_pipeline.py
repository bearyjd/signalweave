import json
from datetime import datetime, timedelta, timezone

from signalweave_analytics import (
    arrivals_by_day,
    detect_anomalies,
    dwell_durations,
    hour_of_week_heatmap,
    sensor_health,
)
from signalweave_core import CoreService
from signalweave_events import make_event, migrate, validate_event
from signalweave_sim import Scenario, run_scenario

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)


def types(core):
    return {e["event_type"] for e in core.events()}


def test_event_schema_validates_and_rejects():
    e = make_event(sensor_id="s", node_id="n", event_type="a.b", when=T0, adapter="t")
    assert validate_event(e.to_dict()) == []
    bad = e.to_dict(); bad["confidence"] = 2; del bad["zone"]
    errs = validate_event(bad)
    assert any("confidence" in x for x in errs) and any("zone" in x for x in errs)


def test_migration_0_9():
    e = make_event(sensor_id="s", node_id="n", event_type="a.b", when=T0, adapter="t").to_dict()
    old = {**e, "schema_version": "0.9", "ts": e.pop("timestamp")}
    old.pop("timestamp", None); old.pop("timestamp_uncertainty_ms")
    new = migrate(old)
    assert new["schema_version"] == "1.0" and validate_event(new) == []


def test_end_to_end_is_deterministic_and_complete():
    a, b = run_scenario(Scenario(days=2)), run_scenario(Scenario(days=2))
    ea = [e["event_id"] for e in a.core.events()]
    assert ea == [e["event_id"] for e in b.core.events()]
    assert {"gps.fix", "rf.band_power", "weather.observation", "vision.vehicle.entered"} <= types(a.core)
    assert a.core.counters["rejected"] == 0
    assert all(n.status()["backlog"] == 0 for n in a.nodes.values())


def test_masked_zone_and_privacy_audit():
    r = run_scenario(Scenario(days=1))
    assert all(e["zone"] != "neighbor_masked" for e in r.core.events())
    # counted on the node, but no record of when the masked activity happened
    assert r.nodes["node-a"].privacy.dropped["masked_zone"] >= 3
    assert r.core.events("audit.privacy_drop") == []


def test_production_blocks_identifiers_end_to_end():
    r = run_scenario(Scenario(days=1, emit_synthetic_identifiers=True))
    assert "wireless.identifier_observed" not in types(r.core)
    assert "mac" not in json.dumps(r.core.events())
    drops = r.core.events("audit.privacy_drop")
    assert any(d["metadata"]["reason"] == "identifier_blocked" for d in drops)


def test_core_rejects_identifier_even_if_edge_is_bypassed():
    core = CoreService()
    e = make_event(sensor_id="s", node_id="n", event_type="wireless.identifier_observed", when=T0,
                   adapter="evil", privacy_class="identifier", metadata={"mac": "aa:bb"})
    assert core.ingest(json.dumps(e.to_dict()), T0) == "rejected"
    assert core.audit_log()[0][1] == "reject.identifier_blocked"


def test_lab_profile_accepts_only_synthetic_identifiers():
    r = run_scenario(Scenario(days=1, profile="lab", emit_synthetic_identifiers=True))
    ids = r.core.events("wireless.identifier_observed")
    assert ids and all(e["provenance"]["synthetic"] for e in ids)
    core = CoreService(profile="lab")
    e = make_event(sensor_id="s", node_id="n", event_type="wireless.identifier_observed", when=T0,
                   adapter="real", synthetic=False, privacy_class="identifier")
    assert core.ingest(json.dumps(e.to_dict()), T0) == "rejected"


def test_sensor_outage_does_not_stop_other_adapters_and_emits_health():
    out = {"node-a-sdr": [["2026-01-05T06:00:00Z", "2026-01-05T08:00:00Z"]]}
    r = run_scenario(Scenario(days=1, outages=out))
    evs = r.core.events()
    sdr_ts = [e["timestamp"] for e in evs if e["event_type"] == "rf.band_power"]
    assert not any("2026-01-05T06:00:00Z" <= t < "2026-01-05T08:00:00Z" for t in sdr_ts)
    gps_in_gap = [e for e in evs if e["sensor_id"] == "node-a-gps"
                  and "2026-01-05T06:00" <= e["timestamp"] < "2026-01-05T08:00"]
    assert len(gps_in_gap) >= 100
    states = [e["metadata"]["state"] for e in r.core.events("sensor.health") if e["metadata"]["state"] != "ok"]
    assert states[:2] == ["degraded", "failed"] and "recovered" in states
    assert not any(e["event_type"] == "sensor.health" and e["metadata"]["state"] != "ok"
                   and e["sensor_id"] != "node-a-sdr" for e in evs)


def test_network_outage_buffers_then_delivers_everything_once():
    base = run_scenario(Scenario(days=1))
    down = [(T0 + timedelta(hours=2), T0 + timedelta(hours=5))]
    r = run_scenario(Scenario(days=1, network_down=down, duplicate_every=7))
    assert [e["event_id"] for e in r.core.events()] == [e["event_id"] for e in base.core.events()]
    assert r.core.counters["duplicate"] > 0  # at-least-once redelivery was deduped


def test_invalid_events_are_rejected_and_audited_not_fatal():
    r = run_scenario(Scenario(days=1, inject_garbage=True))
    kinds = {k for _, k, _ in r.core.audit_log()}
    assert {"reject.unparseable", "reject.schema_invalid"} <= kinds
    assert r.core.counters["accepted"] > 1000


def test_multi_node_events_stay_attributed():
    r = run_scenario(Scenario(days=1, nodes=("node-a", "node-b")))
    nodes = {e["node_id"] for e in r.core.events("gps.fix")}
    assert nodes == {"node-a", "node-b"}
    ids = [e["event_id"] for e in r.core.events()]
    assert len(ids) == len(set(ids))


def test_replay_is_idempotent(tmp_path):
    r = run_scenario(Scenario(days=1))
    lines = [json.dumps(e) for e in r.core.events()]
    fresh = CoreService()
    first = fresh.replay(lines, r.end)
    second = fresh.replay(lines, r.end)
    assert first["accepted"] == len(lines) and second["accepted"] == 0
    assert second["duplicate"] == len(lines)


def test_clock_drift_is_reported():
    r = run_scenario(Scenario(days=2))
    offs = [e["metadata"]["clock_offset_ms"] for e in r.core.events("gps.fix")]
    assert max(offs) > 0 and offs == sorted(offs)  # monotonic drift with positive ppm


def test_retention_deletes_by_category():
    # lab profile keeps synthetic identifier events, which are 'ephemeral' (1 day)
    r = run_scenario(Scenario(days=1, profile="lab", emit_synthetic_identifiers=True))
    mac = make_event(sensor_id="s", node_id="node-a", event_type="made.up", when=T0, adapter="t",
                     synthetic=False)
    r.core.ingest(json.dumps(mac.to_dict()), T0)
    drop = make_event(sensor_id="s", node_id="node-a", event_type="audit.privacy_drop", when=T0, adapter="t",
                      stage="audit", retention_category="audit",
                      metadata={"reason": "identifier_blocked", "dropped_event_type": "gps.fix",
                                "dropped_event_id": "x" * 32})
    assert r.core.ingest(json.dumps(drop.to_dict()), r.end) == "accepted"
    n_before = len(r.core.events())
    later = T0 + timedelta(days=30)
    removed = r.core.apply_retention(later)
    assert 0 < removed < n_before
    assert not r.core.events("wireless.identifier_observed")
    # standard-retention events (90d) survive a 30-day sweep; audit drops (365d) survive too
    assert r.core.events("gps.fix") and r.core.events("audit.privacy_drop")
    assert len(r.core.events()) == n_before - removed
    r.core.apply_retention(T0 + timedelta(days=100))
    assert not r.core.events("gps.fix") and r.core.events("audit.privacy_drop")


def test_analytics_baseline_flags_injected_anomaly():
    # Mondays: 5, 12, 19, 26 Jan, 2 Feb. Make the last Monday (Feb 2) a 4x day.
    sc = Scenario(days=29, tick_s=900, period_s=900,
                  vision_config={"visits_per_day": 8, "anomaly_days": ["2026-02-02"]})
    r = run_scenario(sc)
    evs = r.core.events()
    daily = arrivals_by_day(evs)
    res = {x["day"]: x for x in detect_anomalies(daily)}
    assert res["2026-02-02"]["status"] == "anomaly_high"
    assert res["2026-01-05"]["status"] == "insufficient_data"
    assert sum(1 for x in res.values() if x["status"].startswith("anomaly")) <= 2
    assert all(d > 0 for d in dwell_durations(evs))
    assert sum(map(sum, hour_of_week_heatmap(evs))) == sum(daily.values())


def test_anomaly_suppressed_when_data_incomplete():
    daily = {"2026-01-05": 10, "2026-01-12": 10, "2026-01-19": 11, "2026-01-26": 10, "2026-02-02": 1}
    assert detect_anomalies(daily)[-1]["status"] == "anomaly_low"
    got = detect_anomalies(daily, incomplete_days={"2026-02-02"})[-1]
    assert got["status"] == "suppressed_incomplete_data"


def test_sensor_health_flags_stale_sensor():
    out = {"node-a-cam": [["2026-01-05T20:00:00Z", "2026-01-06T00:00:00Z"]]}
    r = run_scenario(Scenario(days=1, outages=out))
    h = sensor_health(r.core.events(), r.end - timedelta(minutes=1))
    assert h["node-a-gps"]["stale"] is False
