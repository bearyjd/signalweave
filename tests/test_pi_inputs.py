import io
from pathlib import Path

import pytest


@pytest.fixture
def inputs(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import pi_inputs
    return pi_inputs


def test_synthetic_scene_changes(inputs):
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    from signalweave_adapter_vision.zones import Zone
    masks = [Zone("hidden", ((0, 0), (0.25, 0), (0.25, 1), (0, 1)))]
    rng = np.random.default_rng(124)
    scene = rng.integers(10, 200, (48, 64, 3), dtype=np.uint8)
    original = inputs.scene(scene, masks)
    assert inputs.compare(original, inputs.scene(scene + 35, masks)) == "stable"
    scene[:, :15] = 0
    assert inputs.compare(original, inputs.scene(scene, masks)) == "stable"
    assert inputs.compare(original, inputs.scene(np.roll(scene, 4, axis=1), masks)) == "review"
    assert inputs.compare(original, inputs.scene(np.zeros_like(scene), masks)) == "uncertain"
    assert inputs.compare(original, inputs.scene(scene, masks)) == "stable"


@pytest.mark.parametrize("mode,expected", [(1, "none"), (2, "2d"), (3, "3d"), (5, "unknown")])
def test_local_fix_only(inputs, monkeypatch, mode, expected):
    class Local(io.BytesIO):
        def sendall(self, data):
            assert b"WATCH" in data

        def makefile(self, mode):
            return self

        def settimeout(self, seconds):
            assert seconds <= 5

    def connect(address, timeout):
        assert address == ("127.0.0.1", 2947)
        return Local(('{"class":"TPV","mode":%s,"lat":1.2345,"lon":2.3456}\n' % mode).encode())

    monkeypatch.setattr(inputs.socket, "create_connection", connect)
    result = inputs.gps_status(5)
    assert result["gpsd"] and result["fix"] == expected
    assert "lat" not in result and "lon" not in result
    assert (result["first_fix_s"] is not None) == (mode in (2, 3))


@pytest.mark.parametrize("temp,flags,free,age", [(80000, 0, 3, 1), (0, 0, 3, 1), (45000, 1, 3, 1),
                                                 (45000, 0x10000, 3, 1), (45000, 0, 1, 1), (45000, 0, 3, 31)])
def test_trial_stops_on_bad_monitoring(inputs, temp, flags, free, age):
    from pi_trial import safeguards
    safeguards(45000, 0, 3 * 1024**3, 5)
    with pytest.raises(RuntimeError):
        safeguards(temp, flags, free * 1024**3, age)


def test_trial_camera_requires_local_masked_configuration(inputs):
    from pi_trial import camera_spec
    settings = dict(type="camera", id="cam", source="/dev/video0", detector="yolox", model="/opt/model", masks=[])
    assert camera_spec({"adapter": [settings]}, "cam")["masks"] == []
    for changes in [{"preview_path": "image"}, {"source": "http://example.invalid"}, {"model": "relative"}]:
        with pytest.raises(ValueError):
            camera_spec({"adapter": [settings | changes]}, "cam")


def test_delivery_overlap_and_delayed_ack(inputs):
    from pi_delivery_check import check_batch
    old = [(1, "first", 1), (2, "later", 0)]
    assert check_batch(old, 0, set()) == (2, {"first"}, {"later"})
    assert check_batch([(2, "later", 1), (3, "new", 1)], 2, {"later"}) == (3, {"later", "new"}, set())
    for rows in [[], [(1, "first", 1)], [(3, "new", 1)], [(2, "other", 1), (3, "new", 1)]]:
        with pytest.raises(ValueError):
            check_batch(rows, 2, {"later"})


def test_supervisor_heartbeat(inputs, tmp_path, monkeypatch):
    import pi_trial
    heartbeat = tmp_path / "alive"
    with pytest.raises(FileNotFoundError):
        pi_trial.require_supervisor(heartbeat)
    heartbeat.touch()
    baseline = heartbeat.stat().st_mtime
    monkeypatch.setattr(pi_trial.time, "time", lambda: baseline + 150)
    pi_trial.require_supervisor(heartbeat)
    for now in (baseline + 151, baseline - 30):
        monkeypatch.setattr(pi_trial.time, "time", lambda now=now: now)
        with pytest.raises(RuntimeError):
            pi_trial.require_supervisor(heartbeat)


def test_replaced_spool_with_reused_sequence(inputs):
    from pi_delivery_check import check_batch
    with pytest.raises(ValueError, match="checkpoint"):
        check_batch([(1, "replaced", 1), (2, "new", 1)], 1, set(), previous_id="original")


def test_monitor_rejects_stale_spool_but_allows_final_snapshot(inputs, monkeypatch):
    import pi_delivery_check as delivery

    def output(command, **kwargs):
        return b'[[1, "old", 1]]' if command[0] == "ssh" else b"0"

    monkeypatch.setattr(delivery.subprocess, "check_output", output)
    clock = [0]
    monkeypatch.setattr(delivery.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(delivery.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    delivery.monitor("localhost", "fixture", "core", 0, 2)
    with pytest.raises(RuntimeError, match="no new"):
        delivery.monitor("localhost", "fixture", "core", 60, 10)
