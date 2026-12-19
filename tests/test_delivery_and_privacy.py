import ast
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_core import CoreService
from signalweave_core.mqtt_ingest import handle
from signalweave_core.service import MAX_PAYLOAD
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool
from signalweave_edge.config import build_adapters, load
from signalweave_events import make_event
from signalweave_events.privacy import QUALITY_FLAGS, violation

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)


def ev(event_type="weather.observation", metadata=None, **kw):
    if metadata is None:
        metadata = {"temp_c": 1} if event_type == "weather.observation" else {}
    return make_event(sensor_id="s", node_id="n", event_type=event_type, when=T0, adapter="t",
                      metadata=metadata, **kw)


def node(transport, **kw):
    cfg = load(None, {"SW_NODE_ID": "n"})
    n = EdgeNode("n", build_adapters(cfg), PrivacyFilter(PrivacyPolicy(masked_zones=frozenset(
        cfg.masked_zones)), "n"), Spool(), transport, require_ack=True, **kw)
    n.start()
    return n


def test_events_stay_buffered_until_core_confirms_them():
    t, core = MemoryTransport(), CoreService()
    n = node(t, retry_after=0)
    n.tick(T0)  # broker accepts, but nobody is listening: core is absent
    pending = n.spool.backlog()
    assert pending > 0

    def deliver(topic, payload):
        ack = handle(core, topic, payload, T0)
        t.acks.append(json.loads(ack[1])["event_id"])

    t.subscribers.append(deliver)
    n.flush()
    assert n.spool.backlog() == 0 and len(core.events()) == pending


def test_unconfirmed_events_are_not_republished_before_the_retry_delay():
    t = MemoryTransport()
    n = node(t, retry_after=60)
    n.tick(T0)
    first = len(t.log)
    n.flush()
    assert len(t.log) == first


def test_rejected_events_are_acknowledged_so_the_edge_stops_retrying():
    core = CoreService()
    bad = json.dumps(ev("made.up").to_dict()).encode()
    topic, ack = handle(core, "signalweave/v1/n/events", bad, T0)
    assert topic == "signalweave/v1/n/acks" and json.loads(ack)["outcome"] == "rejected"


def test_node_cannot_publish_as_another_node():
    core = CoreService()
    _, ack = handle(core, "signalweave/v1/other/events", json.dumps(ev().to_dict()).encode(), T0)
    assert json.loads(ack)["outcome"] == "rejected"
    assert core.audit_log()[-1][1] == "reject.node_mismatch" and core.events() == []


def test_allowlist_rejects_unregistered_types_keys_and_wrong_types():
    assert violation(ev(metadata={"temp_c": 4}).to_dict()) is None
    assert violation(ev("made.up").to_dict()) == "unregistered_event_type"
    assert violation(ev(metadata={"note": "x"}).to_dict()) == "unregistered_metadata"
    assert violation(ev(metadata={"temp_c": "warm"}).to_dict()) == "unregistered_metadata"


def test_identifier_shaped_values_are_blocked_even_under_innocent_keys():
    for value in ("aa:bb:cc:dd:ee:ff", "AA-BB-CC-DD-EE-FF", "356938035643809", "310150123456789"):
        assert violation(ev("contact.state", {"name": value}).to_dict()) == "identifier_blocked", value
        assert violation(ev(zone=value).to_dict()) == "identifier_blocked", value
    assert violation(ev(metadata={"temp_c": 356938035643809}).to_dict()) == "unregistered_metadata"


def test_audit_never_stores_rejected_values_and_detects_tampering():
    core = CoreService()
    bad = ev().to_dict()
    bad["metadata"] = "aa:bb:cc:dd:ee:ff"  # wrong type: validator messages would quote it
    core.ingest(json.dumps(bad), T0)
    bad["metadata"], bad["aa:bb:cc:dd:ee:ff"] = {}, 1
    core.ingest(json.dumps(bad), T0)
    core.ingest(b"x" * (MAX_PAYLOAD + 1), T0)
    assert "aa:bb" not in json.dumps(core.audit_log())
    assert core.audit_log()[-1][1] == "reject.oversized" and core.verify_audit()
    core.db.execute("DELETE FROM audit WHERE id=2")
    assert not core.verify_audit()


def test_fractional_timestamps_sort_and_filter_in_time_order():
    core = CoreService()
    for i, delta in enumerate((timedelta(milliseconds=500), timedelta(0), timedelta(seconds=1))):
        e = make_event(sensor_id="s", node_id="n", event_type="weather.observation", when=T0 + delta,
                       adapter="t", event_id=f"event-{i}-xx", metadata={"temp_c": 1})
        core.ingest(json.dumps(e.to_dict()), T0)
    assert [e["event_id"] for e in core.events()] == ["event-1-xx", "event-0-xx", "event-2-xx"]
    assert len(core.events(since="2026-01-05T00:00:00.1Z")) == 2


def test_retention_setting_persists_and_deletion_is_audited(tmp_path):
    db = str(tmp_path / "c.db")
    core = CoreService(db)
    core.ingest(json.dumps(ev().to_dict()), T0)
    core.set_retention({"standard": 1}, T0, "admin")
    assert CoreService(db).apply_retention(T0 + timedelta(days=2)) == 1
    core.ingest(json.dumps(ev().to_dict()), T0)
    n = core.delete_events(T0, "admin", since="2026-01-01T00:00:00Z", until="2026-02-01T00:00:00Z")
    assert n == 1 and core.audit_log()[-1][1] == "data.deleted"


def test_adapter_error_text_is_redacted():
    class Boom:
        sensor_id, health = "s", __import__("signalweave_sdk").AdapterHealth()
        synthetic = True

        def start(self): ...
        def poll(self, now):
            raise RuntimeError("lost device aa:bb:cc:dd:ee:ff")

    core, t = CoreService(), MemoryTransport()
    n = EdgeNode("n", [Boom()], PrivacyFilter(PrivacyPolicy(), "n"), Spool(), t)
    t.subscribers.append(lambda topic, p: core.ingest(p, T0))
    n.tick(T0)
    [e] = core.events("sensor.health")
    assert e["metadata"]["error"] == "RuntimeError" and "lost device" not in json.dumps(e)


def test_heartbeats_mark_gaps_as_incomplete_but_quiet_days_as_complete():
    from signalweave_analytics import incomplete_days

    def beat(hours, state="ok"):
        return make_event(sensor_id="n-cam", node_id="n", event_type="sensor.health",
                          when=T0 + timedelta(hours=hours), adapter="t", metadata={"state": state}).to_dict()

    every_10_min = [beat(i / 6) for i in range(6 * 72)]
    end = T0 + timedelta(hours=72)
    assert incomplete_days(every_10_min, now=end) == {"2026-01-08"}  # only the unfinished day
    holed = [e for e in every_10_min if not "2026-01-06T05" < e["timestamp"] < "2026-01-06T09"]
    assert incomplete_days(holed, now=end) == {"2026-01-06", "2026-01-08"}
    died = [e for e in every_10_min if e["timestamp"] < "2026-01-06T12"]
    assert incomplete_days(died, now=end) == {"2026-01-06", "2026-01-07", "2026-01-08"}


def test_quiet_sensor_keeps_reporting_a_heartbeat():
    core, t, clock = CoreService(), MemoryTransport(), [T0]
    t.subscribers.append(lambda topic, p: core.ingest(p, clock[0]))  # received when it was sent: stale is by receipt
    cfg = load(None, {"SW_NODE_ID": "n"})
    cfg.adapters = [{"type": "sim-vision", "id": "cam", "visits_per_day": 0}]
    n = EdgeNode("n", build_adapters(cfg), PrivacyFilter(PrivacyPolicy(), "n"), Spool(), t)
    n.start()
    for i in range(61):
        clock[0] = T0 + timedelta(minutes=i)
        n.tick(clock[0])
    beats = [e for e in core.events("sensor.health") if e["metadata"]["state"] == "ok"]
    assert len(beats) == 13 and beats[0]["provenance"]["synthetic"] is True
    assert core.sensor_status(T0 + timedelta(minutes=61))["n-cam"]["stale"] is False


def test_home_assistant_gets_discovery_and_aggregate_states_only():
    from zoneinfo import ZoneInfo

    from signalweave_core.homeassistant import messages

    core = CoreService()
    for i, (etype, meta) in enumerate((("vision.vehicle.entered", {"track_id": "t1"}),
                                       ("presence.enrolled_device", {"enrollment_ref": "tablet", "present": True}))):
        e = make_event(sensor_id=f"s{i}", node_id="n", event_type=etype, when=T0, adapter="t", metadata=meta)
        assert core.ingest(json.dumps(e.to_dict()), T0) == "accepted"
    out = dict(messages(core, T0 + timedelta(minutes=1), ZoneInfo("UTC")))
    config = json.loads(out["homeassistant/sensor/signalweave_arrivals_today/config"])
    assert out[config["state_topic"]] == "1" and out["signalweave/v1/state/vehicles_present"] == "1"
    assert out["signalweave/v1/state/presence/tablet"] == "ON"
    assert "track_id" not in json.dumps(out) and "t1" not in out.values()


def test_an_unregistered_quality_flag_is_refused_at_the_edge_and_in_core():
    bad = ev(quality_flags=["made_up"])
    assert violation(bad.to_dict()) == "invalid_label"
    edge = PrivacyFilter(PrivacyPolicy(), "n")
    out = edge.apply([bad], T0)
    assert [e.event_type for e in out] == ["audit.privacy_drop"] and out[0].metadata["reason"] == "invalid_label"
    assert edge.dropped == {"invalid_label": 1}
    core = CoreService()
    assert core.ingest(json.dumps(bad.to_dict()), T0) == "rejected" and core.events() == []
    [detail] = [row[0] for row in core.db.execute("SELECT detail FROM audit")]
    assert "made_up" not in detail
    assert core.db.execute("SELECT kind FROM audit").fetchone()[0].endswith("invalid_label")


@pytest.mark.parametrize("flag", sorted(QUALITY_FLAGS))
def test_each_registered_quality_flag_is_accepted(flag):
    e = ev(quality_flags=[flag])
    assert PrivacyFilter(PrivacyPolicy(), "n").apply([e], T0) == [e]
    assert CoreService().ingest(json.dumps(e.to_dict()), T0) == "accepted"


def test_every_quality_flag_used_by_an_adapter_is_registered():
    used = set()
    for path in (Path(__file__).resolve().parents[1] / "adapters").rglob("*.py"):
        for node_ in ast.walk(ast.parse(path.read_text())):
            exprs = []
            if isinstance(node_, ast.keyword) and node_.arg == "quality_flags":
                exprs = [node_.value]
            elif isinstance(node_, (ast.Assign, ast.AugAssign)):
                targets = node_.targets if isinstance(node_, ast.Assign) else [node_.target]
                if any(isinstance(t, ast.Name) and t.id == "flags" for t in targets):
                    exprs = [node_.value]
            elif (isinstance(node_, ast.Call) and isinstance(node_.func, ast.Attribute)
                    and isinstance(node_.func.value, ast.Name) and node_.func.value.id == "flags"):
                exprs = node_.args
            used |= {c.value for x in exprs for c in ast.walk(x)
                     if isinstance(c, ast.Constant) and isinstance(c.value, str)}
    assert {"no_fix", "uncalibrated", "overflow", "rate_corrected", "rate_suspect"} <= used <= QUALITY_FLAGS


@pytest.mark.parametrize("sensor_id", ["AA-BB-CC-DD-EE-FF", "356938035643809", "n1-356938035643809"])
def test_the_audit_event_for_a_drop_never_carries_an_identifier_shaped_sensor_id(sensor_id):
    bad = make_event(sensor_id=sensor_id, node_id="n1", event_type="contact.state", when=T0, adapter="x",
                     metadata={"name": "door", "open": True})
    assert violation(bad.to_dict()) == "identifier_blocked"
    out = PrivacyFilter(PrivacyPolicy(), "n1").apply([bad], T0)
    assert [e.event_type for e in out] == ["audit.privacy_drop"]
    audit = out[0].to_dict()
    assert violation(audit) is None
    assert sensor_id not in json.dumps(audit)
    assert out[0].metadata["reason"] == "identifier_blocked"


def test_the_audit_event_for_a_drop_keeps_a_benign_sensor_id():
    bad = make_event(sensor_id="door-1", node_id="n1", event_type="contact.state", when=T0, adapter="x",
                     metadata={"name": "door", "open": True, "mac": "x"})
    out = PrivacyFilter(PrivacyPolicy(), "n1").apply([bad], T0)
    assert [e.event_type for e in out] == ["audit.privacy_drop"]
    assert out[0].sensor_id == "door-1"
