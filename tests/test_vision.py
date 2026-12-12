import os
from datetime import datetime, timedelta, timezone

import pytest

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")

from signalweave_adapter_vision.camera import CameraAdapter
from signalweave_adapter_vision.detector import Detection, YoloxDetector, dominant_color
from signalweave_adapter_vision.tracker import Tracker
from signalweave_adapter_vision.zones import apply_masks, parse_zones
from signalweave_events import validate_event
from signalweave_events.privacy import violation

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)
DRIVE = {"name": "driveway", "polygon": [[0, 0.5], [1, 0.5], [1, 1], [0, 1]]}
MASK = {"name": "neighbor", "polygon": [[0, 0], [0.5, 0], [0.5, 1], [0, 1]]}


def at(s):
    return T0 + timedelta(seconds=s)


def car(x, y=0.8, score=0.9):
    return Detection("vehicle", (x, y - 0.2, x + 0.3, y), score, "car", "red")


def test_zone_entry_dwell_exit_and_occlusion():
    tr = Tracker(parse_zones([DRIVE]), min_hits=3, max_age_s=5)
    assert tr.update([car(0.1)], at(0)) == [] and tr.update([car(0.12)], at(1)) == []
    [entered] = tr.update([car(0.14)], at(2))
    assert (entered.action, entered.zone) == ("entered", "driveway")
    assert tr.update([], at(4)) == []  # briefly hidden: still the same visit
    assert tr.update([car(0.3)], at(6)) == []
    [left] = tr.update([], at(20))
    assert left.action == "exited" and left.dwell_s == 4 and left.direction == "right"


def test_one_frame_false_positive_is_ignored_and_returning_is_a_new_track():
    tr = Tracker(parse_zones([DRIVE]), min_hits=3, max_age_s=2)
    tr.update([car(0.5)], at(0))
    assert tr.update([], at(10)) == []
    ids = []
    for start in (20, 60):
        for i in range(3):
            out = tr.update([car(0.5)], at(start + i))
        ids.append(out[0].track.track_id)
        tr.update([], at(start + 20))
    assert ids[0] != ids[1]  # no re-identification across visits


def test_masked_pixels_are_black_and_input_is_untouched():
    frame = np.full((100, 200, 3), 255, np.uint8)
    out = apply_masks(frame, parse_zones([MASK]))
    assert out[:, :99].max() == 0 and out[:, 102:].min() == 255 and frame.min() == 255


def test_bad_polygons_are_refused():
    with pytest.raises(ValueError):
        parse_zones([{"name": "z", "polygon": [[0, 0], [2, 0], [1, 1]]}])


@pytest.mark.parametrize("bgr,name", [((0, 0, 220), "red"), ((220, 60, 20), "blue"), ((10, 10, 10), "black"),
                                      ((240, 240, 240), "white")])
def test_dominant_color(bgr, name):
    assert dominant_color(np.full((50, 50, 3), bgr, np.uint8), (0, 0, 1, 1)) == name


class SpyDetector:
    def __init__(self):
        self.max_left = 0

    def detect(self, frame):
        self.max_left = max(self.max_left, int(frame[:, : frame.shape[1] // 2 - 2].max()))
        return [car(0.6)]


def video(path, frames):
    w = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 5, (320, 240))
    for f in frames:
        w.write(f)
    w.release()


def test_camera_masks_before_detection_and_preview_and_emits_valid_events(tmp_path):
    video(tmp_path / "v.avi", [np.full((240, 320, 3), 200, np.uint8)] * 6)
    spy, preview = SpyDetector(), tmp_path / "p.jpg"
    cam = CameraAdapter("cam", "n", {"source": str(tmp_path / "v.avi"), "masks": [MASK], "zones": [DRIVE],
                                     "preview_path": str(preview), "preview_period_s": 0}, detector=spy)
    events = [e for i in range(6) for e in cam.poll(at(i))]
    assert spy.max_left <= 8  # JPEG noise only
    assert cv2.imread(str(preview))[:, :300].max() <= 8
    [e] = events
    assert e.event_type == "vision.vehicle.entered" and e.zone == "driveway"
    assert validate_event(e.to_dict()) == [] and violation(e.to_dict()) is None
    with pytest.raises(ConnectionError):
        cam.poll(at(7))  # end of file surfaces to the supervisor


def test_motion_detector_reports_movement_only(tmp_path):
    still = np.zeros((240, 320, 3), np.uint8)
    moving = []
    for i in range(15):
        f = still.copy()
        cv2.rectangle(f, (10 + i * 6, 130), (70 + i * 6, 200), (255, 255, 255), -1)
        moving.append(f)
    video(tmp_path / "m.avi", [still] * 15 + moving)
    cam = CameraAdapter("cam", "n", {"source": str(tmp_path / "m.avi"), "detector": "motion"})
    events = [e for i in range(30) for e in cam.poll(at(i * 0.2))]
    assert events and {e.event_type for e in events} == {"vision.motion.detected"}
    assert all(violation(e.to_dict()) is None for e in events)
    assert min(e.timestamp for e in events) >= "2026-01-05T00:00:03"  # nothing during the still part


@pytest.mark.skipif(not (os.environ.get("SW_TEST_MODEL") and os.environ.get("SW_TEST_IMAGE")),
                    reason="set SW_TEST_MODEL (yolox_nano.onnx) and SW_TEST_IMAGE (YOLOX assets/dog.jpg)")
def test_real_model_finds_the_dog_and_vehicles():
    found = YoloxDetector(os.environ["SW_TEST_MODEL"]).detect(cv2.imread(os.environ["SW_TEST_IMAGE"]))
    assert {(d.kind, d.category) for d in found} >= {("animal", "dog"), ("vehicle", "bicycle")}
    assert all(0 <= v <= 1 for d in found for v in d.box)
