"""Camera adapter: frames -> masks -> detector -> tracker -> zone events.

Tested with video files only. USB (V4L2) and RTSP sources are hardware-untested.

config: source (device index, path or URL), detector ("yolox" | "motion"), model (ONNX path),
zones / masks ([{name, polygon}]), preview_path, preview_period_s, min_hits, max_age_s.
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime

from signalweave_sdk import Capabilities, SensorAdapter, not_after, seconds_since

from .detector import MotionDetector, YoloxDetector
from .tracker import Tracker, Transition
from .zones import apply_masks, parse_zones

FRAME_STALE_S = 10.0
log = logging.getLogger("signalweave.camera")


class _LiveReader:
    """Opens and reads a live source on its own thread, so an unreachable camera never blocks
    polling, and keeps only the newest frame so a slow detector never works through a backlog.
    Only this thread touches the capture, including releasing it."""

    def __init__(self, open_capture):
        self._open_capture, self._frame, self._lock = open_capture, None, threading.Lock()
        self._seq, self._taken, self._stop = 0, 0, threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        capture = None
        try:
            capture = self._open_capture()
            while capture.isOpened() and not self._stop.is_set():
                ok, frame = capture.read()
                if not ok:
                    break
                with self._lock:
                    self._frame, self._seq = frame, self._seq + 1
        except Exception as exc:  # noqa: BLE001 - the class only: messages can quote a URL with credentials
            log.warning("camera reader stopped: %s", type(exc).__name__)
        finally:
            if capture is not None:
                capture.release()

    def read(self):
        """New frame, or None if none since last time. Raises once the stream has ended."""
        with self._lock:
            if self._seq != self._taken:
                self._taken = self._seq
                return self._frame
        if not self._thread.is_alive():
            raise ConnectionError("cannot open camera source, or the stream ended")
        return None

    def close(self) -> None:
        """Does not wait for a blocked open or read; the thread releases the capture when it returns."""
        self._stop.set()
        self._thread.join(timeout=0.2)


def _capture(source):
    import cv2

    if str(source).startswith(("rtsp://", "rtsps://")):  # bound how long a dead address hangs
        return cv2.VideoCapture(source, cv2.CAP_FFMPEG, [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000,
                                                         cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000])
    return cv2.VideoCapture(source)


class CameraAdapter(SensorAdapter):
    adapter_name = "camera"

    def __init__(self, *a, detector=None, **kw):
        super().__init__(*a, **kw)
        self.masks = parse_zones(self.config.get("masks", []))
        zones = parse_zones(self.config.get("zones", [{"name": "frame",
                                                       "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]]}]))
        self.tracker = Tracker(zones, min_hits=int(self.config.get("min_hits", 3)),
                               max_age_s=float(self.config.get("max_age_s", 5)))
        self._detector = detector
        self._reader: _LiveReader | None = None
        self._file = None
        self._last_frame_at: datetime | None = None
        self._opened_at: datetime | None = None
        self._last_preview: datetime | None = None
        self._attempts = 0  # consecutive failures, for reconnect backoff
        self._retry_from: datetime | None = None

    def capabilities(self) -> Capabilities:
        kinds = ("motion.detected",) if self.config.get("detector") == "motion" else (
            "person.entered", "person.exited", "vehicle.entered", "vehicle.exited")
        return Capabilities(tuple(f"vision.{k}" for k in kinds), timestamp_precision_ms=200.0,
                            requires_hardware=True, notes="no identity, plates or faces")

    remote_settings = frozenset({"zones"})

    def check_remote(self, key, value):
        if key != "zones":
            raise ValueError(f"{key} cannot be changed remotely")
        parse_zones(value)

    def apply_remote(self, key, value):
        self.check_remote(key, value)
        # Masked zones stay, and stay first: the tracker picks the first zone that holds a track, so a pushed
        # zone covering a masked area never takes its activity. Tracks in a removed zone leave through the
        # usual debounce.
        kept = [z for z in self.tracker.zones if z.name in self.protected_zones]
        self.tracker.zones = kept + [z for z in parse_zones(value) if z.name not in self.protected_zones]

    def describe_zones(self):
        return [(z.name, [round(v, 4) for p in z.polygon for v in p]) for z in self.tracker.zones]

    def _make_detector(self):
        if self.config.get("detector", "yolox") == "motion":
            return MotionDetector()
        return YoloxDetector(self.config["model"], threshold=float(self.config.get("threshold", 0.35)))

    def _open(self) -> None:
        source = self.config["source"]
        if isinstance(source, int) or str(source).startswith(("/dev/", "rtsp://", "rtsps://")):
            self._reader = _LiveReader(lambda: _capture(source))
            return
        cap = _capture(source)
        if not cap.isOpened():
            raise ConnectionError("cannot open camera source")  # URL may embed credentials: not echoed
        self._file = cap

    def _read(self):
        if self._reader:
            return self._reader.read()
        ok, frame = self._file.read()
        if not ok:
            raise ConnectionError("end of video")
        return frame

    def stop(self) -> None:
        self._close()
        super().stop()

    def _close(self) -> None:
        if self._reader:
            self._reader.close()
        if self._file:
            self._file.release()
        self._reader = self._file = None
        self._last_frame_at = self._opened_at = None  # a reopened stream gets a fresh grace period
        if path := self.config.get("preview_path"):  # do not leave a picture of the property behind
            for leftover in (path, f"{path}.tmp"):
                try:
                    os.remove(leftover)
                except FileNotFoundError:
                    pass

    def poll(self, now: datetime):
        if self._detector is None:
            self._detector = self._make_detector()
        if self._reader is None and self._file is None and self._attempts:
            self._retry_from = not_after(self._retry_from, now)
            if seconds_since(now, self._retry_from) < min(5 * 2 ** (self._attempts - 1), 60):
                raise ConnectionError("waiting to reconnect")
        try:
            if self._reader is None and self._file is None:
                self._open()
                self._opened_at = now
            frame = self._read()
            if frame is None:
                self._opened_at = not_after(self._opened_at, now)
                self._last_frame_at = not_after(self._last_frame_at, now)
                if seconds_since(now, self._last_frame_at or self._opened_at) > FRAME_STALE_S:
                    raise TimeoutError("camera stopped delivering frames")
                return []
        except Exception:
            self._close()
            self._attempts, self._retry_from = min(self._attempts + 1, 10), now
            raise
        self._attempts = 0
        self._last_frame_at = now
        masked = apply_masks(frame, self.masks)
        detections = self._detector.detect(masked)
        events = [e for t in self.tracker.update(detections, now) if (e := self._event(t))]
        self._write_preview(masked, now)
        self.health.events_emitted += len(events)
        return events

    def _event(self, t: Transition):
        from signalweave_events import make_event

        track = t.track
        if track.kind == "motion":
            if t.action != "entered":
                return None
            event_type = "vision.motion.detected"
            x1, y1, x2, y2 = track.box
            meta = {"area_fraction": round((x2 - x1) * (y2 - y1), 4)}
        else:
            event_type = f"vision.{track.kind}.{t.action}"
            meta = {"track_id": track.track_id, "direction": t.direction}
            if t.dwell_s is not None:
                meta["dwell_s"] = round(t.dwell_s, 1)
            if track.kind == "vehicle":
                meta |= {"category": track.category, "color": track.color}
            elif track.kind == "animal":
                meta["category"] = track.category
        return make_event(
            sensor_id=self.sensor_id, node_id=self.node_id, event_type=event_type, when=t.at,
            adapter=self.adapter_name, adapter_version=self.adapter_version, zone=t.zone,
            confidence=round(min(1.0, track.score), 3), stage="derived", privacy_class="sensitive",
            timestamp_uncertainty_ms=500.0, metadata=meta)

    def _write_preview(self, frame, now: datetime) -> None:
        path = self.config.get("preview_path")
        period = float(self.config.get("preview_period_s", 2))
        if not path or seconds_since(now, self._last_preview) < period:
            return
        import cv2

        small = cv2.resize(frame, (640, max(1, round(640 * frame.shape[0] / frame.shape[1]))))
        ok, jpg = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 70])
        if ok:  # atomic replace: only the latest masked frame ever exists on disk
            tmp = f"{path}.tmp"
            with open(tmp, "wb") as f:
                f.write(jpg.tobytes())
            os.chmod(tmp, 0o640)
            os.replace(tmp, path)
            self._last_preview = now
