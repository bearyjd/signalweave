"""Regression tests for the findings of the security review."""
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_edge import PrivacyFilter, PrivacyPolicy, Spool
from signalweave_events import make_event, validate_event

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)
MAC = "aa:bb:cc:dd:ee:ff"


def doc(event_type="weather.observation", metadata=None, when=T0, node="n", **kw):
    return make_event(sensor_id="s", node_id=node, event_type=event_type, when=when, adapter="t",
                      metadata={"temp_c": 1} if metadata is None else metadata, **kw).to_dict()


def ingest(core, d, **kw):
    return core.ingest(json.dumps(d), T0, **kw)


@pytest.mark.parametrize("payload", [b"[]", b'"text"', b"1", b"null", b"\xff\xfe", b"[" * 5000,
                                     json.dumps({**doc(), "zone": "\ud800"}).encode()])
def test_no_payload_stops_core(payload):
    core = CoreService()
    assert core.ingest(payload, T0) == "rejected"
    assert ingest(core, doc()) == "accepted" and core.verify_audit()


@pytest.mark.parametrize("change", [{"timestamp": "2026-02-30T00:00:00Z"},
                                    {"metadata": {"temp_c": float("nan")}},
                                    {"metadata": {"temp_c": float("inf")}},
                                    {"metadata": {}},                       # required key missing
                                    {"metadata": {"temp_c": "warm"}}])
def test_values_that_would_break_readers_are_refused(change):
    core = CoreService()
    assert ingest(core, {**doc(), **change}) == "rejected" and core.events() == []


@pytest.mark.parametrize("event_type,metadata", [
    ("contact.state", {"name": "John Smith, 12 Elm St", "open": True}),
    ("sensor.health", {"state": "failed", "error": "could not reach rtsp://user:pw@cam"}),
    ("vision.vehicle.entered", {"track_id": "1", "color": "plate ABC123"}),
])
def test_there_is_no_free_text_field(event_type, metadata):
    assert ingest(CoreService(), doc(event_type, metadata)) == "rejected"


def test_sender_cannot_choose_how_long_data_is_kept_or_date_it_in_the_future():
    core = CoreService()
    ingest(core, doc("rf.spectrum", {"band": "ism", "bins_dbm": [-90.0]}, retention_category="long"))
    assert core.events()[0]["retention_category"] == "short"
    assert ingest(core, doc(when=T0 + timedelta(days=400))) == "deferred" and len(core.events()) == 1


def test_one_node_cannot_suppress_or_forge_another_nodes_events():
    core = CoreService()
    mine, theirs = doc(node="a", event_id="same-event-id"), doc(node="b", event_id="same-event-id")
    assert ingest(core, theirs, source_node="a") == "rejected"  # forged
    assert ingest(core, mine, source_node="a") == "accepted"
    assert ingest(core, theirs, source_node="b") == "accepted"  # not treated as a duplicate


def test_audit_log_never_repeats_sender_text():
    core = CoreService()
    ingest(core, {**doc(), "event_id": MAC})
    ingest(core, {**doc(), "event_id": "my-secret-value", "event_type": "x.y", MAC: 1})
    assert core.audit_log() and MAC not in json.dumps(core.audit_log())
    assert "my-secret-value" not in json.dumps(core.audit_log())


def test_masked_zone_activity_leaves_no_record_at_all():
    f = PrivacyFilter(PrivacyPolicy(masked_zones=frozenset({"neighbor"})), "n")
    e = make_event(sensor_id="s", node_id="n", event_type="vision.motion.detected", when=T0,
                   adapter="t", zone="neighbor", metadata={})
    assert f.apply([e], T0) == [] and f.dropped == {"masked_zone": 1}


def test_delivered_events_leave_no_content_on_the_node():
    spool = Spool()
    for i in range(2):
        spool.enqueue(make_event(sensor_id="s", node_id="n", event_type="weather.observation", when=T0,
                                 adapter="t", metadata={"temp_c": 77}, event_id=f"event-{i}-xx"))
    spool.confirm(["event-0-xx"])
    spool.mark_sent(2)
    assert [r[0] for r in spool.db.execute("SELECT payload FROM spool")] == ["", ""]


def test_parallel_password_guesses_cannot_exceed_the_limit(tmp_path):
    auth = pytest.importorskip("signalweave_api.auth")
    store, allowed = auth.AuthStore(str(tmp_path / "a.db")), []
    threads = [threading.Thread(target=lambda i=i: allowed.append(store.attempt("1.2.3.4", f"u{i % 2}")))
               for i in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(allowed) == 2 * auth.MAX_FAILURES
    assert sum(store.attempt("1.2.3.4", f"other{i}") for i in range(40)) == auth.MAX_FAILURES_PER_IP - 10


def test_oversized_and_unmeasured_request_bodies_are_refused(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app

    c = TestClient(create_app(str(tmp_path / "c.db"), str(tmp_path / "a.db"), secure_cookie=False),
                   base_url="http://localhost")
    h = {"x-signalweave": "1", "content-type": "application/json"}
    assert c.post("/api/login", content=b"x" * 20_000, headers=h).status_code == 413
    assert c.post("/api/login", content=iter([b"{}"]), headers=h).status_code == 411


def test_events_stay_valid_json_after_a_round_trip():
    assert validate_event(json.loads(json.dumps(doc()))) == []
