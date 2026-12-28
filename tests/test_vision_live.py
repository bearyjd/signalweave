"""Live camera sources: detection and tracking run at the camera's rate, not once per poll."""
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("cv2")

from signalweave_adapter_vision import camera
from signalweave_adapter_vision.detector import Detection

LEFT_SIDE = {"name": "left", "polygon": [[0, 0], [0.3, 0], [0.3, 1], [0, 1]]}


def utcnow():
    return datetime.now(timezone.utc)


class FakeCapture:
    """A camera at `fps`. Pixel (0, 0) of each frame is where a person stands, in percent; 0: nobody."""

    def __init__(self, scene, fps=20):
        self.scene, self.period, self.released = scene, 1 / fps, threading.Event()
        self.started = None

    def isOpened(self):  # noqa: N802 - OpenCV's name
        return True

    def read(self):
        time.sleep(self.period)
        self.started = self.started or time.monotonic()
        frame = np.zeros((24, 32, 3), np.uint8)
        frame[0, 0, 0] = self.scene(time.monotonic() - self.started)
        return True, frame

    def release(self):
        self.released.set()


class MarkerDetector:
    def detect(self, frame):
        x = int(frame[0, 0, 0]) / 100
        return [Detection("person", (x, 0.2, x + 0.3, 0.9), 0.9)] if x else []


def walk(t):
    """Someone crosses the picture for one second, between two polls."""
    return round(20 + 40 * (t - 0.6)) if 0.6 <= t < 1.6 else 0


def test_someone_walking_through_a_live_camera_is_counted(monkeypatch):
    monkeypatch.setattr(camera, "_capture", lambda source: FakeCapture(walk))
    cam = camera.CameraAdapter("cam", "n", {"source": "/dev/fake", "max_age_s": 0.5, "hit_period_s": 0.25},
                            detector=MarkerDetector())  # three frames must span 0.45 s, not the default 1.8
    events = []
    before = utcnow()
    try:
        for _ in range(4):  # once a second, as the edge node does
            events += cam.poll(utcnow())
            time.sleep(1)
    finally:
        cam.stop()
    assert [e.event_type for e in events] == ["vision.person.entered", "vision.person.exited"]
    # stamped with the time of the frame, not of the poll that collected it
    assert 0.6 < (datetime.fromisoformat(events[0].timestamp.replace("Z", "+00:00")) - before).total_seconds() < 1.5


# -- the worker's limits ------------------------------------------------------
def standing(t):
    return 40


def live(monkeypatch, scene=standing, detector=None, fps=50, captures=None, **config):
    """A camera adapter on a fake live source."""
    made = [] if captures is None else captures

    def open_capture(source):
        made.append(FakeCapture(scene, fps))
        return made[-1]

    monkeypatch.setattr(camera, "_capture", open_capture)
    return camera.CameraAdapter("cam", "n", {"source": "/dev/fake", **config},
                                detector=detector or MarkerDetector())


def wait_for(condition, seconds=3):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


class Counting(MarkerDetector):
    def __init__(self, takes=0.0):
        self.takes, self.seen, self.gate = takes, [], None

    def detect(self, frame):
        self.seen.append((time.monotonic(), int(frame[0, 0, 1]), int(frame[:, :10, 2].max())))
        if self.gate:
            self.gate.wait(10)
        time.sleep(self.takes)
        return super().detect(frame)


class Numbered(FakeCapture):
    def read(self):
        ok, frame = super().read()
        self.count = getattr(self, "count", 0) + 1
        frame[0, 0, 1] = self.count % 256
        frame[1:, :, 2] = 255
        return ok, frame


@pytest.mark.parametrize("config,limit", [({}, camera.MAX_FPS), ({"max_fps": 10}, 10)])
def test_detection_is_capped(monkeypatch, config, limit):
    spy = Counting()
    cam = live(monkeypatch, detector=spy, **config)
    try:
        cam.poll(utcnow())
        time.sleep(1.2)
    finally:
        cam.stop()
    assert 0.6 * limit <= len(spy.seen) <= 1.2 * limit + 2


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf")])
def test_a_useless_frame_cap_is_refused(value):
    with pytest.raises(ValueError):
        camera.CameraAdapter("cam", "n", {"source": 0, "max_fps": value})


def test_a_slow_detector_takes_the_newest_frame_and_never_delays_a_poll(monkeypatch):
    spy = Counting(takes=0.3)
    cam = live(monkeypatch, detector=spy)
    monkeypatch.setattr(camera, "_capture", lambda source: Numbered(standing, 50))
    try:
        worst = 0.0
        for _ in range(12):
            began = time.monotonic()
            cam.poll(utcnow())
            worst = max(worst, time.monotonic() - began)
            time.sleep(0.1)
    finally:
        cam.stop()
    numbers = [n for _, n, _ in spy.seen]
    assert worst < 0.1
    assert len(numbers) >= 3 and all(b - a >= 10 for a, b in zip(numbers[1:], numbers[2:], strict=False))


def test_an_unplugged_camera_raises_and_is_reopened_after_the_backoff(monkeypatch):
    opened = []
    cam = live(monkeypatch, captures=opened, hit_period_s=0)  # frames only: a quick entry
    cam.poll(utcnow())
    wait_for(lambda: cam._worker.processed >= 3)
    opened[0].read = lambda: (False, None)  # pulled out
    wait_for(opened[0].released.is_set)
    wait_for(lambda: cam._worker.error)
    assert [e.event_type for e in cam.poll(utcnow())] == ["vision.person.entered"]  # seen before it went
    t = utcnow()
    with pytest.raises(ConnectionError, match="stream ended"):
        cam.poll(t)
    with pytest.raises(ConnectionError, match="waiting"):
        cam.poll(t + timedelta(seconds=1))
    assert cam.poll(t + timedelta(seconds=6)) == []  # plugged back in
    wait_for(lambda: len(opened) == 2)
    cam.stop()
    assert opened[1].released.wait(2)


def test_a_blocked_read_goes_stale_and_stop_does_not_wait_for_it(monkeypatch):
    release = threading.Event()

    def blocked(t):
        release.wait(10)
        return 0

    cam = live(monkeypatch, scene=blocked)
    t = utcnow()
    cam.poll(t)
    with pytest.raises(TimeoutError, match="stopped delivering"):
        cam.poll(t + timedelta(seconds=camera.FRAME_STALE_S + 1))
    cam.poll(t + timedelta(seconds=30))
    began = time.monotonic()
    cam.stop()
    assert time.monotonic() - began < 1
    release.set()


def test_stop_abandons_a_blocked_detection_and_nothing_of_it_is_kept(monkeypatch, tmp_path):
    monkeypatch.setattr(camera, "STOP_WAIT_S", 0.3)
    spy, preview = Counting(), tmp_path / "p.jpg"
    spy.gate = threading.Event()
    cam = live(monkeypatch, detector=spy, preview_path=str(preview), preview_period_s=0, min_hits=1)
    try:
        t = utcnow()
        cam.poll(t)
        wait_for(lambda: spy.seen)
        began = time.monotonic()
        assert cam.poll(t) == [] and time.monotonic() - began < 0.1
        monkeypatch.setattr(camera, "STUCK_S", 0.0)
        with pytest.raises(TimeoutError, match="stuck"):
            cam.poll(t)
        monkeypatch.setattr(camera, "STUCK_S", 30.0)
        began = time.monotonic()
        cam.stop()
        assert time.monotonic() - began < 1
        cam.start()
        with pytest.raises(TimeoutError, match="has not returned"):  # no second detection beside it
            cam.poll(utcnow())
    finally:
        spy.gate.set()
    wait_for(lambda: not cam._retired.is_alive())
    assert not preview.exists() and cam.poll(utcnow()) == []
    cam.stop()


def test_live_frames_are_masked_before_detection_and_preview_which_stop_removes(monkeypatch, tmp_path):
    spy, preview = Counting(), tmp_path / "p.jpg"
    cam = live(monkeypatch, detector=spy, preview_path=str(preview), preview_period_s=0,
               masks=[{"name": "neighbor", "polygon": [[0, 0], [0.5, 0], [0.5, 1], [0, 1]]}])
    monkeypatch.setattr(camera, "_capture", lambda source: Numbered(standing, 50))
    cam.poll(utcnow())
    wait_for(preview.exists)
    import cv2

    assert cv2.imread(str(preview))[:, :300, 2].max() <= 8
    cam.stop()
    assert spy.seen and max(masked for _, _, masked in spy.seen) == 0
    assert not preview.exists() and list(tmp_path.iterdir()) == []


def test_zones_can_be_replaced_while_the_camera_runs(monkeypatch):
    cam = live(monkeypatch, zones=[LEFT_SIDE], min_hits=1)
    events = []
    try:
        deadline = time.monotonic() + 1.5
        right = {"name": "right", "polygon": [[0.3, 0], [1, 0], [1, 1], [0.3, 1]]}
        events += cam.poll(utcnow())
        for _ in range(2000):
            cam.apply_remote("zones", [right])
            cam.apply_remote("zones", [LEFT_SIDE])
        cam.apply_remote("zones", [right])
        while not any(e.zone == "right" for e in events):
            assert time.monotonic() < deadline
            events += cam.poll(utcnow())
            time.sleep(0.05)
    finally:
        cam.stop()


def test_the_event_queue_is_bounded(monkeypatch):
    monkeypatch.setattr(camera, "MAX_QUEUED", 3)

    class Crowd:
        def detect(self, frame):
            return [Detection("person", (i / 10, 0.2, i / 10 + 0.05, 0.9), 0.9) for i in range(8)]

    cam = live(monkeypatch, detector=Crowd(), min_hits=1)
    try:
        cam.poll(utcnow())
        wait_for(lambda: cam._dropped)
        assert len(cam.poll(utcnow())) == 3
        cam.poll(utcnow())
        assert cam.health.resource["events_dropped"] == 5.0
    finally:
        cam.stop()


def test_a_detector_that_cannot_load_degrades_the_camera(monkeypatch, tmp_path):
    cam = live(monkeypatch)
    cam._detector = None
    monkeypatch.setattr(cam, "_make_detector", lambda: open(tmp_path / "missing.onnx"))
    deadline = time.monotonic() + 3
    with pytest.raises(FileNotFoundError):
        while time.monotonic() < deadline:  # loaded on the worker, so some poll soon after the first
            cam.poll(utcnow())
            time.sleep(0.01)
    cam.stop()


def test_a_preview_that_cannot_be_written_degrades_health_but_loses_no_events(monkeypatch, tmp_path):
    cam = live(monkeypatch, preview_path=str(tmp_path / "no" / "dir" / "p.jpg"), preview_period_s=0)
    events, errors = [], 0
    try:
        deadline = time.monotonic() + 3
        while not (events and errors):
            assert time.monotonic() < deadline
            try:
                events += cam.poll(utcnow())
            except OSError:
                errors += 1
            time.sleep(0.05)
        assert cam._worker.error is None and [e.event_type for e in events] == ["vision.person.entered"]
    finally:
        cam.stop()


def test_a_first_start_does_not_import_numpy_from_two_threads_at_once():
    """The reader imports OpenCV while the worker loads the detector (onnxruntime); both need numpy, which a
    fresh interpreter cannot import from two threads at once. Seen on the Pi."""
    pytest.importorskip("onnxruntime")
    script = textwrap.dedent("""
        import threading, time
        from signalweave_adapter_vision import camera

        together = threading.Barrier(2)  # so that both imports start at once, every time

        def open_capture():
            together.wait(10)
            return camera._capture("/dev/video-absent")

        def make_detector():
            together.wait(10)
            return __import__("onnxruntime")

        cam = camera.CameraAdapter("cam", "n", {"source": "/dev/video-absent"})
        cam._make_detector = make_detector
        # the two threads as `poll` starts them, but without a poll that could close them under this script
        reader = camera._LiveReader(open_capture)
        worker = camera._LiveWorker(reader, cam._load_detector, cam._process, 0.1, "worker")
        deadline = time.monotonic() + 20
        while worker.error is None or reader._thread.is_alive():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        print(type(worker.error).__name__)
    """)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    for _ in range(3):
        run = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)
        assert run.returncode == 0, run.stderr
        assert run.stdout.strip() == "ConnectionError" and "ImportError" not in run.stderr, run.stderr


def test_the_detector_is_not_loaded_while_opencv_is_still_importing():
    """The same guard, without depending on how two threads happen to be scheduled: a stand-in `cv2` (and the
    `numpy` it imports) whose import lasts until the detector is asked for, or 2 s. The detector must be asked for
    only after that import has ended."""
    script = textwrap.dedent("""
        import importlib.abc, importlib.util, sys, threading, time, types

        importing, asked, imported = threading.Event(), threading.Event(), threading.Event()

        class SlowNumpy(importlib.abc.MetaPathFinder, importlib.abc.Loader):
            def find_spec(self, name, path=None, target=None):
                return importlib.util.spec_from_loader(name, self) if name in ("numpy", "cv2") else None

            def exec_module(self, module):
                if module.__name__ == "numpy":
                    importing.set()
                    asked.wait(2)  # without the guard the detector is asked for now, and this returns at once
                    imported.set()
                    return
                import numpy  # noqa: F401 - as OpenCV does
                module.VideoCapture = lambda source: types.SimpleNamespace(isOpened=lambda: False,
                                                                           release=lambda: None)

        from signalweave_adapter_vision import camera

        assert not {"numpy", "cv2"} & set(sys.modules)  # or the stand-ins would not be used
        sys.meta_path.insert(0, SlowNumpy())
        seen = []

        def make_detector():
            seen.append(imported.is_set())
            asked.set()

        cam = camera.CameraAdapter("cam", "n", {"source": "/dev/video-absent"})
        cam._make_detector = make_detector
        reader = camera._LiveReader(lambda: camera._capture("/dev/video-absent"))
        assert importing.wait(10)  # the reader is inside the import before the worker starts
        worker = camera._LiveWorker(reader, cam._load_detector, cam._process, 0.1, "worker")
        deadline = time.monotonic() + 20
        while worker.error is None:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        print(seen, type(worker.error).__name__)
    """)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    run = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "[True] ConnectionError", run.stdout + run.stderr


@pytest.mark.parametrize("stuck", [False, True])
def test_a_model_still_loading_is_not_a_detection_under_way(monkeypatch, stuck):
    loaded, made, returned = threading.Event(), [], threading.Event()

    def slow_load():
        made.append(1)
        loaded.wait(10)
        returned.set()
        return MarkerDetector()

    cam = live(monkeypatch)
    cam._detector = None
    monkeypatch.setattr(cam, "_make_detector", slow_load)
    t = utcnow()
    try:
        cam.poll(t)
        wait_for(lambda: made and cam._reader.received)
        if stuck:
            monkeypatch.setattr(camera, "STUCK_S", 0.0)
            with pytest.raises(TimeoutError, match="still loading"):
                cam.poll(t)
            monkeypatch.setattr(camera, "STUCK_S", 30.0)
        took = []
        for i in range(1, 6):  # as after a camera fault while loading: reopening is not held up
            cam._close()
            began = time.monotonic()
            assert cam.poll(t + timedelta(seconds=i)) == []
            took.append(time.monotonic() - began)
            wait_for(lambda: cam._worker.loading_since)
        # the shortest of them: a busy machine may stall one of them, one that waits would hold up every one
        # and none of them may wait long: only the first reopen leaves a worker that is really loading
        assert min(took) < 0.1 and max(took) < 2 and not returned.is_set(), took
        loaded.set()
        wait_for(lambda: cam._worker.processed)
        assert made == [1]  # and the model is not loaded a second time
    finally:
        loaded.set()
        cam.stop()


def test_a_fault_is_noticed_while_events_are_queued(monkeypatch):
    release = threading.Event()

    def blocked(t):
        release.wait(10)
        return 0

    cam = live(monkeypatch, scene=blocked)
    try:
        t = utcnow()
        cam.poll(t)
        cam._events.append("seen")  # stands for an event
        assert cam.poll(t + timedelta(seconds=camera.FRAME_STALE_S + 1)) == ["seen"]
        assert cam._reader is None  # closed by that very poll
        with pytest.raises(TimeoutError, match="stopped delivering"):  # and the fault is reported next
            cam.poll(t + timedelta(seconds=camera.FRAME_STALE_S + 2))
    finally:
        release.set()
        cam.stop()


def test_a_finished_reader_keeps_no_frame():
    reader = camera._LiveReader(lambda: FakeCapture(standing, 100))
    wait_for(lambda: reader.received)
    reader.close(wait=1)
    assert reader._frame is None
    with pytest.raises(ConnectionError):
        reader.read()


def test_events_handed_out_with_a_held_fault_are_not_a_recovery(monkeypatch):
    """The node calls a poll that returns events a recovery; not while the camera holds a fault for the next one."""
    from signalweave_edge.node import EdgeNode
    from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
    from signalweave_edge.spool import Spool
    from signalweave_edge.transport import MemoryTransport
    from signalweave_events import make_event

    release = threading.Event()

    def blocked(t):
        release.wait(10)
        return 0

    cam = live(monkeypatch, scene=blocked)
    transport = MemoryTransport()
    node = EdgeNode("n", [cam], PrivacyFilter(PrivacyPolicy(), "n"), Spool(":memory:"), transport, heartbeat_s=1)
    seen = make_event(sensor_id="cam", node_id="n", event_type="vision.person.entered", when=utcnow(),
                      adapter="camera", privacy_class="sensitive", metadata={"track_id": "t1"})
    t = utcnow()
    try:
        node.start()
        node.tick(t)
        cam.health.consecutive_failures, cam.health.state = 1, "degraded"  # as after an earlier fault
        cam._events.append(seen)
        node.tick(t + timedelta(seconds=camera.FRAME_STALE_S + 1))  # events now, the fault at the next poll
        assert cam.fault_pending
        assert (cam.health.state, cam.health.consecutive_failures) == ("degraded", 1)
        node.tick(t + timedelta(seconds=camera.FRAME_STALE_S + 2))
        assert not cam.fault_pending and cam.health.consecutive_failures == 2
    finally:
        release.set()
        node.stop(t)
    sent = [json.loads(body) for _, body in transport.log]
    assert any(e["event_type"] == "vision.person.entered" for e in sent)  # nothing is lost
    assert "recovered" not in [e["metadata"].get("state") for e in sent]


def test_the_detector_tells_idle_threads_not_to_spin(monkeypatch):
    """Spinning between frames cost the Pi over half a core (docs/HARDWARE.md)."""
    ort = pytest.importorskip("onnxruntime")
    from types import SimpleNamespace

    from signalweave_adapter_vision.detector import YoloxDetector

    given = []

    def session(path, options, providers):
        given.append(options)
        return SimpleNamespace(get_inputs=lambda: [SimpleNamespace(name="images", shape=[1, 3, 416, 416])])

    monkeypatch.setattr(ort, "InferenceSession", session)
    YoloxDetector("unused.onnx")
    assert given[0].get_session_config_entry("session.intra_op.allow_spinning") == "0"


def test_a_camera_that_an_earlier_reader_still_holds_works_once_that_lets_go(monkeypatch):
    """A swap (ADR-0031) or off and on again while a driver read hangs: the device is busy for the new camera, which
    says so and tries again by itself."""
    holder, stuck = [], threading.Event()

    class Exclusive(FakeCapture):
        def __init__(self, blocks):
            super().__init__(lambda t: 0)
            self.mine = not holder
            self.blocks = blocks
            if self.mine:
                holder.append(self)

        def isOpened(self):  # noqa: N802
            return self.mine

        def read(self):
            if self.blocks:
                stuck.wait(20)
            return super().read()

        def release(self):
            if self.mine:
                holder.remove(self)
            super().release()

    made = []
    monkeypatch.setattr(camera, "_capture", lambda source: made.append(Exclusive(not made)) or made[-1])
    old, new = (camera.CameraAdapter("cam", "n", {"source": 0}, detector=MarkerDetector()) for _ in range(2))
    old.poll(utcnow())
    until(lambda: holder)
    old.stop()  # comes back although the read does not
    assert holder
    at, faults = utcnow(), []
    try:
        for step in range(40):
            if step == 8:
                stuck.set()
                until(lambda: not holder)
            try:
                new.poll(at + timedelta(seconds=step))
            except ConnectionError as exc:
                faults.append(str(exc))
            time.sleep(0.1)
        assert "cannot open camera source, or the stream ended" in faults
        assert holder == [made[-1]] and new._reader.received > 0
    finally:
        new.stop()


def until(true, seconds=5):
    due = time.monotonic() + seconds
    while not true() and time.monotonic() < due:
        time.sleep(0.01)
    assert true()
