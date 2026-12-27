"""The timeline (ADR-0049): rows of one period, and nothing unknown shown as quiet, stopped or away. Synthetic only."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core.service import CoreService
from signalweave_core.timeline import CELLS, timeline
from signalweave_events import make_event

NOW = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)


def put(core, kind, at, sensor="s", zone=None, **metadata):
    e = make_event(sensor_id=sensor, node_id="n", event_type=kind, when=at, adapter="t", zone=zone, metadata=metadata,
                   synthetic=True)
    got = core.ingest(json.dumps(e.to_dict()).encode(), at)
    assert got == "accepted", list(core.db.execute("SELECT kind, detail FROM audit"))


def ago(**kw):
    return NOW - timedelta(**kw)


def at_cell(hours_ago, hours=24):
    return min(CELLS - 1, int((hours - hours_ago) * CELLS / hours))


@pytest.fixture
def core(tmp_path):
    return CoreService(str(tmp_path / "core.db"))


def band(core, at, level, **more):
    put(core, "rf.band_power", at, sensor="rf", band="ism", center_hz=915e6, bandwidth_hz=2e6, power_dbm=level,
        noise_floor_dbm=-90, occupancy=0.1, **more)


def test_each_row_says_what_is_known_and_nothing_else(core):
    band(core, ago(hours=5), -60)
    band(core, ago(hours=5, seconds=-5), -40, moving=True)
    put(core, "gps.fix", ago(hours=2), sensor="gps", fix="3d", moving=False)
    put(core, "vision.person.entered", ago(hours=1), sensor="cam", zone="Door", track_id="a1")
    out = timeline(core, NOW, 24)
    assert len(out["bands"][0]["cells"]) == CELLS and out["cell_s"] == 900
    cells = out["bands"][0]["cells"]
    assert cells[at_cell(5)] == -40 and sum(v is not None for v in cells) == 1
    moving = out["moving"][0]["cells"]
    assert moving[at_cell(5)] is True and moving[at_cell(2)] is False and moving.count(None) == CELLS - 2
    camera = out["cameras"][0]
    assert camera["zones"] == [{"zone": "Door", "counts": camera["zones"][0]["counts"]}]
    assert sum(camera["zones"][0]["counts"]) == 1 and camera["simulated"] is True


def test_a_device_keeps_its_state_from_before_the_period_and_a_withdrawn_one_is_gone(core):
    put(core, "presence.enrolled_device", ago(hours=30), sensor="lan", enrollment_ref="phone", present=True)
    put(core, "presence.enrolled_device", ago(hours=3), sensor="lan", enrollment_ref="phone", present=False)
    put(core, "presence.enrolled_device", ago(hours=2), sensor="lan", enrollment_ref="tablet", present=True)
    cells = timeline(core, NOW, 24)["devices"][0]["present"]
    assert cells[0] is True and cells[at_cell(3)] is False and cells[-1] is False
    tablet = timeline(core, NOW, 24)["devices"][1]["present"]
    assert tablet[0] is None and tablet[-1] is True
    put(core, "presence.enrolled_device", ago(minutes=1), sensor="lan", enrollment_ref="tablet", present=False,
        withdrawn=True)
    assert [d["ref"] for d in timeline(core, NOW, 24)["devices"]] == ["phone"]


def test_a_camera_that_stopped_reporting_is_not_shown_as_quiet(core):
    for n in range(0, 60, 5):
        put(core, "sensor.health", ago(hours=20, minutes=-n), sensor="cam", state="ok")
    put(core, "vision.person.entered", ago(hours=20, minutes=-10), sensor="cam", zone="Door", track_id="a1")
    watched = timeline(core, NOW, 24)["cameras"][0]["watched"]
    assert watched[-1] != "watched" and watched[at_cell(2)] != "watched"


def test_only_operators_see_it(tmp_path, core):
    auth = AuthStore(str(tmp_path / "auth.db"))
    for role in ("viewer", "operator"):
        auth.set_user(role, "correct horse battery", role)
    app = create_app(str(tmp_path / "core.db"), str(tmp_path / "auth.db"), secure_cookie=False)
    for role, status in (("viewer", 403), ("operator", 200)):
        c = TestClient(app, base_url="http://localhost")
        c.post("/api/login", json={"username": role, "password": "correct horse battery"},
               headers={"X-SignalWeave": "1"})
        assert c.get("/api/timeline").status_code == status
    assert c.get("/api/timeline?hours=999").status_code == 422
