"""Changed radio and detector settings are said (ADR-0029), and only to those who may know. Synthetic only."""

from signalweave_adapter_sdr.spectrum import SpectrumAdapter
from signalweave_adapter_vision.camera import CameraAdapter
from signalweave_api.auth import AuthStore
from signalweave_core import cameras
from signalweave_core.coverage import Scope, coverage
from signalweave_core.timeline import timeline
from signalweave_events.privacy import violation
from test_place_limits import Limits
from test_viewer_zones import H, site  # noqa: F401 - fixture

A, B = "set-ghijklmnopqr", "set-vutsrqponmlk"
RF = Scope(("rf.band_power",), others=True)


def description(adapter="spectrum", settings=A, **more):
    return {"event_id": "0" * 32, "event_type": "sensor.adapter", "node_id": "pi", "sensor_id": "rf",
            "provenance": {"adapter": "edge-supervisor", "adapter_version": "1.0"},
            "metadata": {"adapter": adapter, "synthetic": False, "settings": settings, **more}}


def test_the_settings_of_an_event_are_a_name_of_a_fixed_shape():
    assert violation(description()) is None
    for bad in ("gain 30", "set-ghij", "aa:bb:cc:dd:ee:ff", "set-aabbccddeeff", "set-0123456789ab", 7):
        assert violation(description(settings=bad)), bad


def test_a_radio_names_its_settings_and_not_its_driver():
    def radio(**config):
        return SpectrumAdapter("pi-rf", "pi", {"source": "synthetic", **config}).settings_id()
    assert radio(gain_db=30) == radio(gain_db=30, driver="driver=bladerf,serial=1")
    assert violation(description(settings=radio(gain_db=30))) is None
    assert radio(gain_db=30) != radio(gain_db=31)
    # these change no level of the usual bands
    sweep = {"bands": [{"name": "wide", "center_hz": 433e6, "sample_rate": 2e6}], "gain_db": 20, "for_s": 60}
    assert radio(gain_db=30) == radio(gain_db=30, period_s=9, sweep=sweep, mobile={"period_s": 2})


def test_a_camera_names_the_model_by_its_content_the_threshold_and_the_frame_rate(tmp_path):
    model = tmp_path / "m.onnx"

    def camera(content=b"one", **config):
        model.write_bytes(content)
        return CameraAdapter("pi-cam", "pi", {"source": "x.mp4", "model": str(model), **config}).settings_id()
    assert camera() == camera()
    assert len({camera(), camera(b"two"), camera(threshold=0.5), camera(max_fps=2),
                camera(detector="motion")}) == 5


def radio(site, minutes, settings, version="1.0", sensor="rf", band="ism"):  # noqa: F811
    site.store("sensor.adapter", minutes, sensor=sensor, adapter="spectrum", version=version, synthetic=False,
               vision_events=False, vehicle_events=False, **({"settings": settings} if settings else {}))
    site.ok(minutes, sensor=sensor)
    site.store("rf.band_power", minutes, sensor=sensor, band=band, center_hz=915e6, bandwidth_hz=2e6, power_dbm=-60,
               noise_floor_dbm=-90, occupancy=0.1)


def changes(site, scope):  # noqa: F811
    return [c["what"] for c in coverage(site.core, site.ago(hours=24), site.now, site.now, scope).changes]


def test_changed_radio_settings_are_listed_on_the_radio_page_and_the_timeline(site):  # noqa: F811
    for minutes, settings in ((200, None), (140, A), (80, A), (20, B)):
        radio(site, minutes, settings)  # a node that begins to name its settings has not changed them
    assert changes(site, RF) == ["radio_settings"]
    got = site.client("operator").get("/api/rf?hours=24", headers=H).json()["coverage"]["changes"]
    assert [(c["what"], c["sensor_id"]) for c in got] == [("radio_settings", "rf")]
    assert site.client("viewer").get("/api/rf?hours=24", headers=H).json()["coverage"]["changes"] == []
    out = timeline(site.core, site.now, 24)
    assert [c["what"] for c in out["coverage"]["changes"]] == ["radio_settings"]
    assert len(out["bands"][0]["changed"]) == 1


def test_of_two_radios_only_the_changed_one_is_marked(site):  # noqa: F811
    for minutes, settings, version in ((200, A, "1.0"), (140, B, "1.0"), (20, B, "1.1")):
        radio(site, minutes, settings, version)
        radio(site, minutes, A, sensor="rf2", band="lora")
    assert changes(site, RF) == ["radio_software", "radio_settings"]
    marked = {r["band"]: len(r["changed"]) for r in timeline(site.core, site.now, 24)["bands"]}
    assert marked == {"ism": 2, "lora": 0}


def test_another_sensor_has_no_radio_changes(site):  # noqa: F811
    for sensor, adapter, kind in (("gps", "gpsd", "gps.fix"), ("c9", "camera", None)):
        for minutes, settings, version in ((200, A, "1.0"), (20, B, "1.1")):
            site.store("sensor.adapter", minutes, sensor=sensor, adapter=adapter, version=version, synthetic=False,
                       vision_events=False, vehicle_events=False, settings=settings)
            site.ok(minutes, sensor=sensor)
            if kind:
                site.store(kind, minutes, sensor=sensor, fix="3d")
    assert changes(site, Scope(("rf.band_power", "gps.fix", "vision."), others=True)) == []


def test_changed_detector_settings_are_listed_for_operators_only(site):  # noqa: F811
    for minutes, settings in ((300, A), (240, A), (180, B)):
        site.store("sensor.adapter", minutes, adapter="camera", synthetic=False, vision_events=True,
                   vehicle_events=True, settings=settings)
        site.store("sensor.zones", minutes, zone="Gate", polygon=[0, 0, 1, 0, 1, 1])
        site.ok(minutes)
        site.ok(minutes - 30)
        cameras.update(site.core, site.ago(minutes=minutes - 31))
    scope = Scope(("vision.vehicle.entered",))
    assert "detector_settings" in changes(site, scope)
    assert "detector_settings" not in changes(site, Scope(("vision.vehicle.entered",), viewer_zones=()))


def test_a_limited_account_is_not_told_from_the_cache_what_an_operator_asked(site):  # noqa: F811
    """A camera that the account was not given came within the rule's time. The operator asks first."""
    def heard(minutes, sensor, zone):
        site.report(minutes, zone, sensor=sensor)
        site.ok(minutes, sensor=sensor)

    for minutes in (200, 100, 10, 1):
        heard(minutes, "a-cam", "Gate")
    cameras.update(site.core, site.now)
    heard(9, "b-cam", "Yard")
    heard(1, "b-cam", "Yard")
    cameras.update(site.core, site.now)
    site.visit(5, "Gate", "t1")
    Limits(AuthStore(site.auth)).change("viewer", [("pi", "a-cam", "Gate")])
    rule = {"kind": "activity", "type": "vision.vehicle.entered", "zone": None, "days": list(range(7)), "start": 0,
            "end": 0, "source": "all", "cooldown": 30, "enabled": True}
    operator, viewer = site.client("operator"), site.client("viewer")
    assert operator.post("/api/alerts/rules", json=rule, headers=H).status_code == 200

    def told(who):
        [alert] = who.get("/api/alerts", headers=H).json()["alerts"]
        return alert.get("changes", [])
    assert told(operator) == ["first_report"]
    assert told(viewer) == []


