"""Something not registered on the network (ADR-0048): when, how many, and where the node was. All made up."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from signalweave_adapter_env.presence import Enrollments, PresenceAdapter
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core.alertrules import ACTIVITY_TYPES
from signalweave_core.service import CoreService
from signalweave_core.unrecognized import sightings
from signalweave_events import make_event

T0 = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
PHONE, ROUTER, STRANGER = "02:00:00:00:00:01", "02:00:00:00:00:02", "02:00:00:00:00:99"
OTHER = "02:00:00:00:00:98"


def line(mac, state="REACHABLE", confirmed=1):
    return f"192.168.1.{int(mac[-2:], 16) % 250} dev eth0 lladdr {mac} used 3/{confirmed}/2probes 1 {state}\n"


@pytest.fixture
def node(tmp_path):
    store = Enrollments(str(tmp_path / "e.json"))
    store.add("phone", PHONE, "me")
    store.add("router", ROUTER, "me", own_equipment=True)
    table = tmp_path / "neigh"
    table.write_text(line(PHONE) + line(ROUTER))

    nudged = []

    def make(**config):
        return PresenceAdapter("n-lan", "n", {"enrollments": str(tmp_path / "e.json"), "table": str(table),
                                              "report_unrecognized": True, **config}, nudge=nudged.append)
    return make, table, nudged


def answers(events):
    return [(e.metadata["present"], e.metadata["count"]) for e in events if e.event_type == "presence.unrecognized"]


def run(adapter, start, stop):
    return [e for n in range(start, stop, 30) for e in adapter.poll(T0 + timedelta(seconds=n))]


def test_own_equipment_is_recognised_and_never_reported(node):
    make, _, _ = node
    events = run(make(), 0, 1200)
    assert {e.metadata.get("enrollment_ref") for e in events} == {"phone", None}
    assert answers(events) and set(answers(events)) == {(False, 0)}


def test_strangers_are_counted_with_nothing_about_them_and_are_not_touched(node):
    make, table, nudged = node
    a = make()
    a.poll(T0)
    twice = line(STRANGER).replace("192.168.1.", "fe80::")  # the same device under a second address
    table.write_text(line(PHONE) + line(STRANGER) + twice + line(OTHER))
    events = a.poll(T0 + timedelta(seconds=30))
    assert answers(events) == [(True, 2)]
    sent = json.dumps([e.to_dict() for e in events])
    assert STRANGER not in sent and OTHER not in sent and "192.168" not in sent
    assert STRANGER not in repr(vars(a))
    table.write_text(line(PHONE) + line(STRANGER, "STALE", 500))
    assert answers(run(a, 60, 600)) == []  # nothing is recorded from memory
    assert not nudged
    assert answers(run(a, 600, 900))[0] == (False, 0)


def test_a_number_that_goes_up_and_down_is_not_one_event_a_reading(node):
    make, table, _ = node
    a, events = make(), []
    for n in range(0, 900, 30):
        table.write_text(line(PHONE) + line(STRANGER) + (line(OTHER) if n % 60 else ""))
        events += a.poll(T0 + timedelta(seconds=n))
    assert len(answers(events)) <= 8 and (True, 2) in answers(events)


def test_a_persons_ref_does_not_turn_into_own_equipment(tmp_path):
    store = Enrollments(str(tmp_path / "e.json"))
    store.add("phone", PHONE, "me")
    with pytest.raises(ValueError):
        store.add("phone", PHONE, "me", own_equipment=True)


def test_none_is_said_only_after_watching_a_working_table(node):
    make, table, _ = node
    a = make()
    assert answers(a.poll(T0)) == []
    empty = make()
    table.write_text("")
    assert answers(run(empty, 0, 1800)) == []  # a table with nothing in it proves nothing
    off = make(report_unrecognized=False)
    table.write_text(line(STRANGER))
    assert answers(off.poll(T0)) == []
    assert "presence.unrecognized" not in off.capabilities().event_types


def test_it_is_never_an_alert_rule_type():
    assert "presence.unrecognized" not in ACTIVITY_TYPES


def event(kind, at, metadata, node="n", synthetic=False):
    return json.dumps(make_event(sensor_id=f"{node}-{kind.split('.')[0]}", node_id=node, event_type=kind, when=at,
                                 adapter="test", privacy_class="sensitive", synthetic=synthetic,
                                 metadata=metadata).to_dict()).encode()


def seen(at, count, **kw):
    return event("presence.unrecognized", at, {"present": count > 0, "count": count}, **kw)


def fix(at, lat, **kw):
    return event("gps.fix", at, {"fix": "3d", "lat": lat, "lon": 2.0}, **kw)


def at(minutes):
    return T0 + timedelta(minutes=minutes)


def test_stretches_and_where_the_node_was(tmp_path):
    core = CoreService(str(tmp_path / "core.db"))
    now = at(120)
    for message in (seen(at(0), 1), seen(at(5), 3), seen(at(10), 0),     # one stretch, ended by "none"
                    seen(at(40), 1), seen(at(80), 2),                    # a long silence: two stretches
                    fix(at(1), 10.0), fix(at(6), 10.5), fix(at(5), 20.0, node="other"),
                    fix(at(40), 30.0, synthetic=True), fix(at(75), 40.0)):
        assert core.ingest(message, now) == "accepted"
    got = sightings(core, now, 24)
    assert [(s["from"], s["to"], s["most"], s["lat"]) for s in got["stretches"]] == [
        ("2026-01-05T13:20:00Z", "2026-01-05T13:20:00Z", 2, None),   # the fix is too far away in time
        ("2026-01-05T12:40:00Z", "2026-01-05T12:40:00Z", 1, None),   # a simulated fix places nothing real
        ("2026-01-05T12:00:00Z", "2026-01-05T12:05:00Z", 3, 10.0)]
    assert [(p["lat"], p["count"]) for p in got["points"]] == [(10.0, 1), (10.5, 3)]
    later = sightings(core, at(60 * 48), 24)
    assert (later["stretches"], later["points"], later["more"]) == ([], [], False)


def test_a_long_quiet_time_does_not_push_old_sightings_out(tmp_path):
    core = CoreService(str(tmp_path / "core.db"))
    now = at(60 * 24 * 10)
    assert core.ingest(seen(at(0), 1), at(0)) == "accepted"
    for n in range(1, 2300):
        assert core.ingest(seen(at(n * 5), 0), at(n * 5)) == "accepted"
    got = sightings(core, now, 24 * 30)
    assert [s["most"] for s in got["stretches"]] == [1] and got["more"] is False


def test_only_operators_read_it(tmp_path):
    auth = AuthStore(str(tmp_path / "auth.db"))
    for role in ("viewer", "operator"):
        auth.set_user(role, "correct horse battery", role)
    now = datetime.now(timezone.utc)
    CoreService(str(tmp_path / "core.db")).ingest(seen(now, 1), now)
    app = create_app(str(tmp_path / "core.db"), str(tmp_path / "auth.db"), secure_cookie=False)
    for role, status in (("viewer", 403), ("operator", 200)):
        c = TestClient(app, base_url="http://localhost")
        c.post("/api/login", json={"username": role, "password": "correct horse battery"},
               headers={"X-SignalWeave": "1"})
        assert c.get("/api/unrecognized").status_code == status
        assert "presence.unrecognized" in c.get("/api/events").text if role == "operator" else \
            "presence.unrecognized" not in c.get("/api/events").text
    assert c.get("/api/unrecognized").json()["stretches"][0]["most"] == 1
