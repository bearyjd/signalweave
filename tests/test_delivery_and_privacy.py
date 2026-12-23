import ast
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_core import CoreService
from signalweave_core.mqtt_ingest import handle
from signalweave_core.service import MAX_PAYLOAD
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool
from signalweave_edge.config import build_adapters, load
from signalweave_edge.remote import RemoteControl, RemoteState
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


# -- stop and restart on one spool file ------------------------------------
def own_reports(n):
    """What this process spooled about itself in its first tick: event id -> (sensor, what it said)."""
    found = {}
    for i, payload in n.spool.db.execute("SELECT event_id, payload FROM spool WHERE seq>?", (n.seq_before,)):
        d = json.loads(payload)
        if d["event_type"] in ("sensor.health", "node.status"):
            m = d["metadata"]
            found[i] = (d["sensor_id"], "started" if m.get("started") else m.get("state"))
    return found


def start_up_ids(n):
    """Ids of those reports, which must be one health event per sensor and one status. A sensor the server switched
    off says "disabled", the others and the status say `started`."""
    found = own_reports(n)
    assert sorted(found.values()) == sorted(
        [("n-supervisor", "started")]
        + [(a.sensor_id, "disabled" if a.sensor_id in n.disabled else "started") for a in n.adapters])
    return set(found)


def restarted_node(path, transport, now, remote_path=None):
    cfg = load(None, {"SW_NODE_ID": "n"})
    privacy = PrivacyFilter(PrivacyPolicy(masked_zones=frozenset(cfg.masked_zones)), "n")
    remote = RemoteControl(b"k" * 48, RemoteState(str(remote_path))) if remote_path else None
    n = EdgeNode("n", build_adapters(cfg, 7), privacy, Spool(str(path)), transport, require_ack=True, retry_after=0,
                 status_s=300, instance=7, remote=remote)
    n.seq_before = n.spool.db.execute("SELECT coalesce(max(seq), 0) FROM spool").fetchone()[0]
    n.start()
    n.tick(now)
    return n


@pytest.mark.parametrize("weather_off", [False, True])
@pytest.mark.parametrize("gap_s", [30, 1, -30])  # never the same second twice: see the next test
def test_start_up_events_survive_restarts_and_wait_for_cores_answer(tmp_path, gap_s, weather_off):
    """Every start spools its health and node.status events once, and they stay unsent, across more stops and starts,
    until core answers: neither the broker's acceptance nor a clean stop finishes them."""
    spool, t, core = tmp_path / "spool.db", MemoryTransport(), CoreService()  # nobody listens: accepted, no answer
    remote = tmp_path / "remote.json" if weather_off else None
    if remote:  # what a settings push left behind, as in commands_over_split.sh
        RemoteState(str(remote), last_seq=4, adapters={"n-wx": False}).save()
    wanted, now = set(), T0
    for k in range(4):
        now = T0 + timedelta(seconds=gap_s * k)
        n = restarted_node(spool, t, now, remote)
        assert n.disabled == ({"n-wx"} if weather_off else set())
        ids = start_up_ids(n)
        assert not ids & wanted  # no start reuses an id: INSERT OR IGNORE would drop it silently
        wanted |= ids
        n.flush()
        n.stop(now)  # as main() does on SIGTERM
        n.spool.db.close()
    assert len(wanted) == 4 * 5

    def held(sent):
        return [i for i, in n.spool.db.execute("SELECT event_id FROM spool WHERE sent=?", (sent,)) if i in wanted]

    now += timedelta(seconds=gap_s)
    n = restarted_node(spool, t, now, remote)
    wanted |= start_up_ids(n)
    assert sorted(held(0)) == sorted(wanted) and held(1) == []  # each once, none finished

    def answer(topic, payload):
        ack = json.loads(handle(core, topic, payload, now)[1])
        t.acks.append((ack["event_id"], ack["outcome"]))

    t.subscribers.append(answer)
    n.flush()
    assert n.spool.backlog() == 0 and sorted(held(1)) == sorted(wanted)
    assert wanted <= {i for i, in core.db.execute("SELECT event_id FROM events")}
    assert {o for o, in n.spool.db.execute("SELECT outcome FROM spool")} == {"accepted"}


def test_a_start_in_a_second_an_earlier_start_had_repeats_its_health_ids(tmp_path):
    """The known limit of the test above. Health ids come from the sensor, the state, the whole second and the install
    (ADR-0016: a restarted edge makes its own ids again), so when the clock comes by the same second again the spool
    keeps the first start's health events and drops the second's. node.status has a number per run and is kept."""
    first = restarted_node(tmp_path / "spool.db", MemoryTransport(), T0)
    ids = start_up_ids(first)
    first.stop(T0)
    first.spool.db.close()
    again = restarted_node(tmp_path / "spool.db", MemoryTransport(), T0 + timedelta(seconds=0.4))
    assert list(own_reports(again).values()) == [("n-supervisor", "started")]
    assert ids <= {i for i, in again.spool.db.execute("SELECT event_id FROM spool WHERE sent=0")}


def test_an_answer_that_arrives_as_the_edge_stops_is_kept(tmp_path):
    t = MemoryTransport()
    n = restarted_node(tmp_path / "spool.db", t, T0)
    first, second = sorted(start_up_ids(n))[:2]
    t.acks.append((first, "accepted"))
    n.stop(T0)
    n.spool.db.close()
    again = Spool(str(tmp_path / "spool.db"))
    rows = dict(again.db.execute("SELECT event_id, sent FROM spool"))
    assert rows[first] == 1 and rows[second] == 0


def test_the_spool_keeps_cores_first_answer_and_no_free_text():
    s = Spool()
    for k in range(5):
        s.enqueue(ev(event_id=f"event-{k}-xx"))
    s.confirm([("event-0-xx", "accepted"), ("event-1-xx", "rejected"), ("event-2-xx", "aa:bb:cc:dd:ee:ff"),
               "event-3-xx"])
    s.confirm([("event-0-xx", "duplicate")])  # a second answer changes nothing
    assert s.db.execute("SELECT sent, outcome, payload='' FROM spool ORDER BY seq").fetchall() == [
        (1, "accepted", 1), (1, "rejected", 1), (1, "other", 1), (1, None, 1), (0, None, 0)]


def test_a_spool_of_an_earlier_version_gains_the_outcome_and_keeps_its_rows(tmp_path):
    path = str(tmp_path / "spool.db")
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE spool (seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL,"
                " payload TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0, published_at REAL)")
    old.execute("INSERT INTO spool(event_id, payload) VALUES ('event-0-xx', '{\"event_id\":\"event-0-xx\"}')")
    old.commit()
    old.close()
    for _ in range(2):  # opening it again must not add the column again
        s = Spool(path)
        assert s.backlog() == 1
        s.db.close()
    s = Spool(path)
    s.confirm([("event-0-xx", "duplicate")])
    assert s.db.execute("SELECT sent, outcome FROM spool").fetchall() == [(1, "duplicate")]
