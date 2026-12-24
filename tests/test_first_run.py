"""First run on simulated sensors and the one-step switch to a real one (signalweave_edge.firstrun)."""
import json
import tomllib
from datetime import datetime, timezone

import pytest
from signalweave_edge import firstrun
from signalweave_edge.config import EdgeConfig, build_adapters, load
from signalweave_edge.firstrun import FirstRunError
from signalweave_edge.node import EdgeNode
from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
from signalweave_edge.spool import Spool
from signalweave_edge.transport import MemoryTransport


def test_first_run_profile_is_all_simulated_and_loads(tmp_path):
    path = tmp_path / "edge.toml"
    firstrun.init(path, "node-7")
    cfg = load(str(path), {})
    assert cfg.node_id == "node-7" and cfg.profile == "production" and cfg.clock == "real"
    assert [a["type"] for a in cfg.adapters] == ["sim-gps", "sim-sdr", "sim-vision", "sim-weather"]
    adapters = build_adapters(cfg)
    assert adapters and all(a.synthetic for a in adapters)
    assert all(s["simulated"] for s in firstrun.sensors(path.read_text()))
    # its events say so
    events = [e for a in adapters for e in a.poll(datetime(2026, 3, 2, 0, 30, tzinfo=timezone.utc))]
    assert events and all(e.provenance["synthetic"] is True for e in events)


def test_init_refuses_to_overwrite_without_force(tmp_path):
    path = tmp_path / "edge.toml"
    path.write_text("# mine\n")
    with pytest.raises(FirstRunError, match="--force"):
        firstrun.init(path, "node-1")
    assert path.read_text() == "# mine\n"
    firstrun.init(path, "node-1", force=True)
    assert (tmp_path / "edge.toml.bak").read_text() == "# mine\n"


@pytest.mark.parametrize("bad", ["Node", "1node", "no de", "a" * 50, ""])
def test_init_rejects_a_bad_node_id(tmp_path, bad):
    with pytest.raises(FirstRunError):
        firstrun.init(tmp_path / "edge.toml", bad)
    assert not (tmp_path / "edge.toml").exists()


def test_switch_changes_one_block_and_keeps_the_rest(tmp_path):
    path = tmp_path / "edge.toml"
    firstrun.init(path, "node-1")
    path.write_text(path.read_text() + "\n# a note of mine\n")
    before = path.read_text()
    firstrun.use(path, "gps", "gpsd", {"host": "10.0.0.5"})
    after = path.read_text()
    assert (tmp_path / "edge.toml.bak").read_text() == before
    kinds = {s["id"]: (s["type"], s["simulated"]) for s in firstrun.sensors(after)}
    assert kinds == {"gps": ("gpsd", False), "sdr": ("sim-sdr", True), "cam": ("sim-vision", True),
                     "wx": ("sim-weather", True)}
    assert "# a note of mine" in after and "visits_per_day = 1000" in after  # untouched
    cfg = load(str(path), {})
    gps = next(a for a in cfg.adapters if a["id"] == "gps")
    assert gps == {"type": "gpsd", "id": "gps", "host": "10.0.0.5", "port": 2947, "position": False}
    built = {a.sensor_id: a for a in build_adapters(cfg)}
    assert built["node-1-gps"].synthetic is False and built["node-1-sdr"].synthetic is True


def test_switch_back_to_simulated(tmp_path):
    path = tmp_path / "edge.toml"
    firstrun.init(path, "node-1")
    firstrun.use(path, "gps", "gpsd", {})
    firstrun.use(path, "gps", "sim-gps", {})
    assert all(s["simulated"] for s in firstrun.sensors(path.read_text()))
    assert "port" not in path.read_text().split("[[adapter]]")[1]  # the real block's settings are gone


def test_switch_presets_are_valid_toml_with_nested_values(tmp_path):
    path = tmp_path / "edge.toml"
    firstrun.init(path, "node-1")
    firstrun.use(path, "sdr", "sdr", {})
    zones = [{"name": "drive", "polygon": [[0, 0], [1, 0], [1, 1]]}]
    firstrun.use(path, "cam", "camera", {"source": "/dev/video2", "zones": zones})
    cfg = load(str(path), {})
    sdr = next(a for a in cfg.adapters if a["id"] == "sdr")
    assert sdr["bands"] == [{"name": "ism_915", "center_hz": 915e6, "sample_rate": 2e6}] and sdr["source"] == "soapy"
    cam = next(a for a in cfg.adapters if a["id"] == "cam")
    assert cam["source"] == "/dev/video2" and cam["detector"] == "motion" and cam["zones"][0]["name"] == "drive"


@pytest.mark.parametrize("sensor, kind, why", [
    ("nope", "gpsd", "no sensor"), ("gps", "teleporter", "unknown adapter type"),
    ("gps", "isolated", "plugins need"), ("gps", "sim-gps\nid", "unknown adapter type")])
def test_switch_refusals_leave_the_file_alone(tmp_path, sensor, kind, why):
    path = tmp_path / "edge.toml"
    firstrun.init(path, "node-1")
    before = path.read_text()
    with pytest.raises(FirstRunError, match=why):
        firstrun.use(path, sensor, kind, {})
    assert path.read_text() == before and not (tmp_path / "edge.toml.bak").exists()


def test_a_setting_that_makes_toml_invalid_is_refused(tmp_path):
    path = tmp_path / "edge.toml"
    firstrun.init(path, "node-1")
    before = path.read_text()
    with pytest.raises(FirstRunError):
        firstrun.use(path, "gps", "gpsd", {"bad key": 1})
    assert path.read_text() == before and not list(tmp_path.glob("*.check"))


def test_cli(tmp_path, capsys):
    cfg = str(tmp_path / "edge.toml")
    assert firstrun.main(["--config", cfg, "init", "--node-id", "node-9"]) == 0
    assert firstrun.main(["--config", cfg, "use", "gps", "gpsd", "--set", "port=2948", "--set", "host=gps.lan"]) == 0
    capsys.readouterr()
    assert firstrun.main(["--config", cfg, "status"]) == 0
    out = capsys.readouterr().out
    assert "gps" in out and "real" in out and out.count("SIMULATED") == 3
    assert firstrun.main(["--config", cfg, "use", "gps", "bogus"]) == 1
    assert firstrun.main(["--config", str(tmp_path / "none.toml"), "status"]) == 1
    assert firstrun.main(["--config", cfg, "use", "gps", "gpsd", "--set", "oops"]) == 1
    assert firstrun.parse_setting("n=3") == ("n", 3) and firstrun.parse_setting("h=gps.lan") == ("h", "gps.lan")


def test_switch_keeps_tables_after_the_adapters(tmp_path):
    path = tmp_path / "edge.toml"
    firstrun.init(path, "node-1")
    path.write_text(path.read_text() + '\n[extra]\nmasked_zones = ["a"]\n')
    firstrun.use(path, "gps", "gpsd", {})  # an early block
    assert 'masked_zones = ["a"]' in path.read_text()
    last = firstrun.sensors(path.read_text())[-1]["id"]
    firstrun.use(path, last, "sim-weather", {})  # the block right before the table
    text = path.read_text()
    assert 'masked_zones = ["a"]' in text and text.count("[[adapter]]") == 4
    import tomllib
    assert tomllib.loads(text)["extra"]["masked_zones"] == ["a"]


def test_first_run_camera_sensor_id_is_judged_for_completeness(tmp_path):
    # the camera outage checks select sensor ids ending "-cam"; the node id is prefixed to the adapter id
    path = tmp_path / "edge.toml"
    firstrun.init(path, "node-1")
    firstrun.use(path, "cam", "camera", {})
    ids = [a.sensor_id for a in build_adapters(load(str(path), {}))]
    assert "node-1-cam" in ids and "node-1-cam".endswith("-cam")


def test_documented_commands_take_config_after_the_subcommand(tmp_path, capsys):
    cfg = str(tmp_path / "edge.toml")  # the form docs/DEPLOYMENT.md shows
    assert firstrun.main(["init", "--config", cfg, "--node-id", "node-pi"]) == 0
    assert firstrun.main(["status", "--config", cfg]) == 0
    assert firstrun.main(["use", "gps", "gpsd", "--config", cfg]) == 0
    assert firstrun.main(["remove", "wx", "--config", cfg]) == 0
    capsys.readouterr()
    assert firstrun.main(["status", "--config", cfg]) == 0
    assert "wx" not in capsys.readouterr().out


def test_remove_drops_one_sensor_and_keeps_the_rest(tmp_path):
    text = firstrun.first_run_text("node-1") + '\n[extra]\nk = 1\n'
    out = firstrun.drop(text, "wx")
    assert [s["id"] for s in firstrun.sensors(out)] == ["gps", "sdr", "cam"]
    assert tomllib_loads(out)["node"]["id"] == "node-1" and tomllib_loads(out)["extra"] == {"k": 1}
    with pytest.raises(FirstRunError):
        firstrun.drop(text, "nope")


def tomllib_loads(text):
    import tomllib
    return tomllib.loads(text)


def test_built_first_run_camera_outage_is_a_gap_in_the_days_that_are_left_out(tmp_path):
    """End to end: the sensor that the node really makes is on the list of cameras."""
    from datetime import timedelta

    from signalweave_core import CoreService, cameras
    from signalweave_core.arrivals import arrivals
    from signalweave_events import make_event
    path = tmp_path / "edge.toml"
    firstrun.init(path, "node-1")
    sid = next(a.sensor_id for a in build_adapters(load(str(path), {})) if a.sensor_id.endswith("cam"))
    assert sid == "node-1-cam"
    t0 = datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc)
    core = CoreService()
    says = make_event(sensor_id=sid, node_id="node-1", event_type="sensor.adapter", when=t0, adapter="t",
                      synthetic=True, metadata={"adapter": "sim-vision", "version": "1", "synthetic": True,
                                                "vision_events": True, "vehicle_events": True})
    assert core.ingest(json.dumps(says.to_dict()), t0) == "accepted"
    for i in range(6 * 72):
        when = t0 + timedelta(minutes=10 * i)
        if "2026-01-06T05" < when.isoformat() < "2026-01-06T09":
            continue  # the camera is silent for four hours
        e = make_event(sensor_id=sid, node_id="node-1", event_type="sensor.health", when=when, adapter="t",
                       metadata={"state": "ok"}, synthetic=True)
        assert core.ingest(json.dumps(e.to_dict()), when) == "accepted"
    now = t0 + timedelta(hours=72)
    cameras.update(core, now)
    assert arrivals(core, t0, now, timezone.utc, None).skip == {"2026-01-06", "2026-01-08"}


def test_commands_find_the_file_through_sw_edge_config_and_the_error_says_how(tmp_path, capsys, monkeypatch):
    cfg = tmp_path / "elsewhere" / "edge.toml"
    cfg.parent.mkdir()
    assert firstrun.main(["init", "--config", str(cfg), "--node-id", "node-pi"]) == 0
    monkeypatch.chdir(tmp_path)  # no ./edge.toml here, as after `init --config ~/sw-edge/edge.toml`
    monkeypatch.delenv("SW_EDGE_CONFIG", raising=False)
    capsys.readouterr()
    assert firstrun.main(["use", "gps", "gpsd"]) == 1  # the documented line without the flag, nothing to find
    err = capsys.readouterr().err
    assert "--config" in err and "SW_EDGE_CONFIG" in err and "run `init` first" in err  # says how to point at the file
    monkeypatch.setenv("SW_EDGE_CONFIG", str(cfg))  # the documented `export SW_EDGE_CONFIG=...`
    assert firstrun.main(["use", "gps", "gpsd"]) == 0
    assert firstrun.main(["remove", "wx"]) == 0
    capsys.readouterr()
    assert firstrun.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "gps" in out and "wx" not in out


def test_a_value_that_the_sensor_refuses_is_not_saved(tmp_path, capsys):
    path = tmp_path / "edge.toml"
    firstrun.init(path, "n1")
    before = path.read_bytes()
    for words in (["use", "gps", "gpsd", "--set", "position=False"], ["use", "gps", "sim-gps", "--set", "position=no"]):
        assert firstrun.main(["--config", str(path), *words]) == 1
        assert "true or false" in capsys.readouterr().err and path.read_bytes() == before
    assert firstrun.main(["--config", str(path), "use", "gps", "gpsd", "--set", "position=false"]) == 0
    for on, said in (("false", "new readings do not say where it is"), ("true", "its readings say where it is")):
        assert firstrun.main(["--config", str(path), "use", "gps", "gpsd", "--set", f"position={on}"]) == 0
        assert said in capsys.readouterr().out


def test_a_sensor_that_cannot_be_made_fails_alone(caplog):
    secret = "rtsp://me:hunter2@cam"
    cfg = EdgeConfig(node_id="n", adapters=[
        {"type": "sim-gps", "id": "gps", "position": secret}, {"type": "nonsense", "id": "x"},
        {"type": "sim-weather", "id": "wx"}])
    with pytest.raises(ValueError):
        build_adapters(cfg)
    node = EdgeNode("n", build_adapters(cfg, strict=False), PrivacyFilter(PrivacyPolicy(), "n"), Spool(":memory:"),
                    MemoryTransport())
    node.start()
    for _ in range(6):
        node.tick(datetime(2026, 1, 5, tzinfo=timezone.utc))
    states = {name: a["state"] for name, a in node.status()["adapters"].items()}
    assert states == {"n-gps": "failed", "n-x": "failed", "n-wx": "running"}
    assert "adapter n-gps failed: ValueError" in caplog.text and "hunter2" not in caplog.text
    node.stop(datetime(2026, 1, 5, tzinfo=timezone.utc))


def test_a_broken_gps_is_not_taken_for_a_camera_that_failed():
    """Else core would say that not every camera was watching, and leave the day out."""
    cfg = EdgeConfig(node_id="n", adapters=[{"type": "gpsd", "id": "gps", "position": "false"},
                                            {"type": "camera", "id": "cam", "zones": 5}])
    gps, cam = build_adapters(cfg, strict=False)
    assert not any(t.startswith("vision.") for t in gps.capabilities().event_types)
    with pytest.raises((ValueError, ImportError)):
        cam.capabilities()  # nothing is known of it, so it still counts as a camera that may be missing


@pytest.mark.parametrize("block", ['type = "sim-gps"', 'id = "gps"'])
def test_an_adapter_without_a_type_or_an_id_is_a_configuration_error(tmp_path, block):
    path = tmp_path / "edge.toml"
    path.write_text(f"[[adapter]]\n{block}\n")
    with pytest.raises(ValueError, match="type and an id"):  # the edge ends with status 78, and systemd stops trying
        load(str(path), {})


def test_a_gps_that_keeps_its_position_to_itself_stays_so(tmp_path):
    path = tmp_path / "edge.toml"
    firstrun.init(path, "n1")
    for kind, given in (("gpsd", {"position": False}), ("gpsd", {}), ("sim-gps", {}), ("gpsd", {"port": 1})):
        firstrun.use(path, "gps", kind, given)
        gps = next(a for a in tomllib.loads(path.read_text())["adapter"] if a["id"] == "gps")
        assert gps["type"] == kind and gps["position"] is False
    firstrun.use(path, "gps", "gpsd", {"position": True})  # only on demand
    assert "position = true" in path.read_text()


def test_a_real_gps_sends_its_place_only_on_demand_and_one_that_was_real_before_goes_on(tmp_path):
    path = tmp_path / "edge.toml"

    def gps():
        return next(a for a in tomllib.loads(path.read_text())["adapter"] if a["id"] == "gps")
    firstrun.init(path, "n1")
    firstrun.use(path, "gps", "gpsd", {"position": True})
    assert gps()["position"] is True
    firstrun.use(path, "gps", "gpsd", {"port": 1})
    assert gps()["position"] is True
    before = path.read_text().replace("position = true\n", "")  # as every version before wrote it
    path.write_text(before)
    firstrun.use(path, "gps", "gpsd", {"port": 2})
    assert "position" not in gps() and gps()["port"] == 2
    firstrun.use(path, "gps", "sim-gps", {})
    assert "position" not in gps()
    firstrun.use(path, "gps", "gpsd", {})
    assert gps()["position"] is False


def test_a_place_that_a_prepared_choice_sends_is_neither_ended_nor_taken_over_without_a_word(tmp_path):
    path = tmp_path / "edge.toml"
    firstrun.init(path, "n1")
    firstrun.offer(path, "gps", "gpsd", "roof", {"position": True})
    before = path.read_bytes()
    with pytest.raises(firstrun.FirstRunError, match="position=true or --set position=false"):
        firstrun.use(path, "gps", "gpsd", {"port": 1})
    assert path.read_bytes() == before
    for wanted in (False, True):
        path.write_bytes(before)
        firstrun.use(path, "gps", "gpsd", {"port": 1, "position": wanted})
        firstrun.use(path, "gps", "gpsd", {"port": 2})  # it is real now, and goes on as it is
        gps = next(a for a in tomllib.loads(path.read_text())["adapter"] if a["id"] == "gps")
        assert gps["position"] is wanted and gps["port"] == 2
    path.write_text(path.read_text().replace('type = "gpsd"', "type = 'gpsd'"))
    firstrun.use(path, "gps", "gpsd", {"port": 3})
    path.write_bytes(before)
    firstrun.use(path, "gps", "sim-gps", {})


def test_a_camera_keeps_its_masks_when_it_is_switched(tmp_path):
    path = tmp_path / "edge.toml"
    firstrun.init(path, "porch")
    mask = [{"name": "neighbour", "polygon": [[0, 0], [0.2, 0], [0.2, 1]]}]
    path.write_text(path.read_text().replace("visits_per_day = 1000", f"masks = {firstrun.fmt(mask)}"))

    def cam():
        return next(a for a in tomllib.loads(path.read_text())["adapter"] if a["id"] == "cam")
    firstrun.use(path, "cam", "camera", {"zones": []})
    assert cam()["masks"] == mask
    firstrun.use(path, "cam", "camera", {"detector": "yolox", "model": "m.onnx"})
    assert cam()["masks"] == mask and cam()["zones"] == [] and cam()["detector"] == "yolox"
    firstrun.use(path, "cam", "sim-vision", {})
    firstrun.use(path, "cam", "camera", {"masks": []})  # only on demand
    assert cam()["masks"] == []


def test_the_last_sensor_is_not_removed(tmp_path):
    """Without any, the node would start the simulated ones that it has built in."""
    path = tmp_path / "edge.toml"
    firstrun.init(path, "porch")
    for sid in ("gps", "sdr", "cam"):
        firstrun.remove(path, sid)
    before = path.read_text()
    with pytest.raises(firstrun.FirstRunError, match="only sensor"):
        firstrun.remove(path, "wx")
    assert path.read_text() == before


@pytest.mark.parametrize("words", [("use", "cam", "rtsp://ann:hunter2@10.9.8.7/x"), ("remove", "ann:hunter2"),
                                   ("use", "ann:hunter2", "camera")])
def test_a_slip_is_not_repeated_because_it_can_hold_a_password(words, tmp_path, capsys):
    path = str(tmp_path / "edge.toml")
    assert firstrun.main(["init", "--config", path]) == 0 and firstrun.main([*words, "--config", path]) == 1
    assert "hunter2" not in "".join(capsys.readouterr())
