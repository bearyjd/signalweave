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
