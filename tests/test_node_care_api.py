"""Node care over HTTP (ADR-0024): forget and restore, and what a forgotten node leaves out of the other routes.
Synthetic events only."""
import json
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from signalweave_core import CoreService, cameras
from signalweave_events import make_event
from test_attention_api import client, put, setup  # noqa: F401 - setup is a fixture

H = {"X-SignalWeave": "1"}


@pytest.fixture
def world(setup):  # noqa: F811 - the imported fixture
    """edge-b, silent for two hours, also has a camera that reported zones, says it has no vehicle detector, and
    saw an enrolled device."""
    db, _ = setup
    core = CoreService(db, profile="production")
    t = datetime.now(timezone.utc) - timedelta(minutes=120)
    z = t + timedelta(minutes=20)  # the zones route shows the last 2 hours
    e = make_event(sensor_id="cam", node_id="edge-b", event_type="sensor.zones", when=z, adapter="synthetic",
                   synthetic=True, event_id="nc-zones", zone="Door",
                   metadata={"polygon": [0.6, 0.1, 1.0, 0.1, 1.0, 0.6, 0.6, 0.6]})
    assert core.ingest(json.dumps(e.to_dict()), z) == "accepted"
    put(core, "edge-b", "cam", "sensor.adapter", z, {"adapter": "motion", "synthetic": True, "vision_events": True,
                                                     "vehicle_events": False})
    put(core, "edge-b", "tag", "presence.enrolled_device", t, {"enrollment_ref": "tablet", "present": True})
    core.close()
    return setup


def forget(c, node="edge-b"):
    return c.post("/api/nodes/forget", json={"node": node}, headers=H)


def test_an_admin_forgets_a_silent_node_and_restores_it(world):
    admin = client(world, "admin")
    assert forget(admin, "edge-a").status_code == 409  # it reported a minute ago
    assert "edge-b" in {g["node"] for g in admin.get("/api/attention").json()["nodes"]}
    r = forget(admin)
    assert r.status_code == 200 and r.json() == {"forgotten": True}
    listed = admin.get("/api/nodes/forgotten").json()
    assert [(f["node"], f["by"]) for f in listed] == [("edge-b", "admin")]
    assert "edge-b" not in {g["node"] for g in admin.get("/api/attention").json()["nodes"]}
    assert not any(v["node_id"] == "edge-b" for v in admin.get("/api/sensors").json().values())
    r = admin.post("/api/nodes/restore", json={"node": "edge-b"}, headers=H)
    assert r.status_code == 200 and r.json() == {"restored": True}
    assert admin.post("/api/nodes/restore", json={"node": "edge-b"}, headers=H).json() == {"restored": False}
    assert admin.get("/api/nodes/forgotten").json() == []
    assert any(v["node_id"] == "edge-b" for v in admin.get("/api/sensors").json().values())
    kinds = [r[1] for r in admin.get("/api/audit").json()["records"]]
    assert "node.forgotten" in kinds and "node.restored" in kinds


def test_restore_is_for_admins(world):
    assert client(world, "operator").post("/api/nodes/restore", json={"node": "edge-b"}, headers=H).status_code == 403


def test_a_forgotten_nodes_presence_zones_and_detector_are_left_out(world):
    admin = client(world, "admin")
    assert [p["ref"] for p in admin.get("/api/presence").json()] == ["tablet"]
    assert [z["zone"] for z in admin.get("/api/zones").json()] == ["Door"]
    assert admin.get("/api/summary").json()["needs_detector"] is True
    assert {a["node_id"] for a in admin.get("/api/adapters").json()} == {"edge-b"}
    assert forget(admin).status_code == 200
    assert admin.get("/api/presence").json() == []
    assert admin.get("/api/zones").json() == []
    assert admin.get("/api/summary").json()["needs_detector"] is False
    assert admin.get("/api/adapters").json() == []


def test_the_strip_drops_a_forgotten_node_at_once_and_shows_the_rest(world):
    admin = client(world, "admin")
    strip = admin.get("/api/sensors/timeline").json()
    rows = {(s["node_id"], s["sensor_id"]): s for s in strip["sensors"]}
    assert len(rows["edge-a", "cam"]["cells"]) == 96 and strip["cell_minutes"] == 15
    assert rows["edge-a", "cam"]["cells"][-1] == "failed" and rows["edge-a", "gps"]["cells"][-1] == "ok"
    assert rows["edge-b", "cam"]["cells"][-1] == "silent"
    assert forget(admin).status_code == 200
    again = admin.get("/api/sensors/timeline").json()  # within the minute it is held for: the forget is a new key
    assert {s["node_id"] for s in again["sensors"]} == {"edge-a"}


def test_the_diagnostic_says_what_core_has(world):
    op = client(world, "operator")
    out = op.get("/api/nodes/edge-b/diagnostic").json()
    codes = [line["code"] for line in out["lines"]]
    assert out["node"] == "edge-b" and codes[0] == "last_message" and codes[-1] == "limit"
    assert "2 hours ago" in out["lines"][0]["text"] and "last_status" in codes
    assert op.get("/api/nodes/nobody/diagnostic").status_code == 404
    assert op.get("/api/nodes/bad%20name/diagnostic").status_code == 422
    assert client(world, "viewer").get("/api/nodes/edge-b/diagnostic").status_code == 403


def test_an_admin_says_that_a_silent_camera_was_removed(world):
    def remove(role="admin", **body):
        body = {"node": "edge-b", "sensor": "cam", **body}
        return client(world, role).post("/api/cameras/remove", json=body, headers=H)

    assert remove().status_code == 404  # core has not listed it yet
    core = CoreService(world[0])
    cameras.update(core, datetime.now(timezone.utc))
    assert {(e["node"], e["sensor"]) for e in cameras.load(core)["cameras"]} >= {("edge-a", "cam"), ("edge-b", "cam")}
    core.close()
    assert remove("operator").status_code == 403
    for wrong in ({"at": "yesterday"}, {"at": ""}, {"at": 5}, {"at": "2020-01-01T00:00:00Z"},
                  {"at": "0001-01-01T00:00:00Z"}, {"at": "2199-01-01T00:00:00Z"}, {"sensor": 7}, {"sensor": "a b"},
                  {"node": None}):
        assert remove(**wrong).status_code == 422, wrong
    assert remove(sensor="nobody").status_code == 404
    out = remove().json()
    assert out["removed"] is True and out["at"] < datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    assert remove().status_code == 404
    log = client(world, "admin").get("/api/audit").json()
    assert log["chain_intact"] and [r[2] for r in log["records"] if r[1] == "camera.removed"] == [
        {"by": "admin", "node": "edge-b", "sensor": "cam", "at": out["at"]}]


def test_a_camera_that_reports_cannot_be_removed(world):
    core = CoreService(world[0])
    put(core, "edge-a", "cam", "sensor.health", datetime.now(timezone.utc), {"state": "ok"})
    cameras.update(core, datetime.now(timezone.utc))
    core.close()
    r = client(world, "admin").post("/api/cameras/remove", json={"node": "edge-a", "sensor": "cam"}, headers=H)
    assert r.status_code == 409 and "reported recently" in r.json()["detail"]
