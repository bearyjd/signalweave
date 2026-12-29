"""Camera adapter: frames -> masks -> detector -> tracker -> zone events.

Experimental: tried with video files, and briefly with one USB (V4L2) webcam with nobody in view. RTSP is
hardware-untested.

A live source (device index, /dev/ path, rtsp URL) is read on one thread, and detected and tracked on
another at the camera's rate, at most `max_fps` times a second; `poll` only collects what that produced.
Tracking compares consecutive frames, so it needs several a second: once a poll is too few. A file is
processed one frame per `poll`, stamped with the poll's time.

config: source (device index, path or URL), detector ("yolox" | "motion"), model (ONNX path),
zones / masks ([{name, polygon}]), lines ([{name, points}], EXPERIMENTAL: lines.py),
preview_path, preview_period_s, min_hits, max_age_s,
hit_period_s (the seconds one `min_hits` frame stands for, default 1; files count
frames, default 0), max_fps (live sources only), view_checks (any of "frozen", "blocked" and "moved", default []; live
sources only, EXPERIMENTAL: view.py).

With `preview_path` set, a sidecar `<preview_path>.tracks.json` is written beside each preview frame
(EXPERIMENTAL, W10): the boxes of the latest detections (class, normalised corners) for the zone editor's overlay, and
the coarse start/stop/dwell counts that the suggested-zones heuristic reads (coverage.py). Boxes touching a privacy mask
or a masked zone are left out, and all of them if the camera was not told which zones are masked. Numbers only, replaced
atomically, removed when the camera closes.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import deque
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from signalweave_sdk import Capabilities, Reason, SensorAdapter, fingerprint, not_after, seconds_since

from .coverage import Coverage, box_masked
from .detector import MotionDetector, YoloxDetector, clothing_colors
from .lines import parse_lines
from .tracker import Tracker, Transition
from .view import CHECKS, FAULTS, PERIOD_S, REPEATS, REPEATS_STREAM, Frozen, View
from .zones import Blackout, Zone, parse_zones

FRAME_STALE_S = 10.0
MAX_FPS = 8.0  # see docs/HARDWARE.md for what it costs on a Pi 5
MAX_QUEUED = 1000  # events waiting for a poll; beyond that the oldest are dropped
STUCK_S = 30.0  # one detection, or loading the model, taking longer is taken to be stuck
STOP_WAIT_S = 2.0  # how long `stop` waits for a detection or a model load to end
SIDECAR = ".tracks.json"  # beside the preview frame: latest boxes and coarse counts (EXPERIMENTAL, W10)
MAX_BOXES = 50
log = logging.getLogger("signalweave.camera")
_IMPORTS = threading.Lock()


VIEW_TOLD_S = 3600.0  # what the view is like is repeated this often
VIEW_AGAIN_S = 600.0  # and a change is told no sooner than this after the last report
VIEW_ERRORS = 10  # looks in a row that failed, before the check begins anew


class PictureFrozen(Exception):
    """The camera keeps sending the same picture. Core knows this fault by the name of the class."""


def _import_libraries() -> None:
    """The reader needs OpenCV while the worker loads the detector (onnxruntime). Both import numpy, which fails
    if two threads are the first to do so, so whichever comes first finishes it alone."""
    with _IMPORTS:
        import cv2  # noqa: F401 - imports numpy too


class _LiveReader:
    """Opens and reads a live source on its own thread, so an unreachable camera never blocks
    polling, and keeps only the newest frame so a slow detector never works through a backlog.
    Only this thread touches the capture, including releasing it."""

    def __init__(self, open_capture):
        self._open_capture, self._frame, self._lock = open_capture, None, threading.Lock()
        self._at: datetime | None = None
        self._seq, self._taken, self._stop = 0, 0, threading.Event()
        self.new = threading.Event()  # set when there may be something new for `read`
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
                    self._frame, self._at, self._seq = frame, datetime.now(timezone.utc), self._seq + 1
                self.new.set()
        except Exception as exc:  # noqa: BLE001 - the class only: messages can quote a URL with credentials
            log.warning("camera reader stopped: %s", type(exc).__name__)
        finally:
            if capture is not None:
                capture.release()
            with self._lock:  # keep no picture once the stream is over
                self._frame, self._taken = None, self._seq
            self.new.set()

    @property
    def received(self) -> int:
        """Frames read so far, taken or not."""
        return self._seq

    def read(self):
        """(new frame, when it was read), or None if none since last time. Raises once the stream has ended."""
        with self._lock:
            if self._seq != self._taken:
                self._taken = self._seq
                frame, self._frame = self._frame, None
                return frame, self._at
        if not self._thread.is_alive():
            raise ConnectionError(Reason("cannot open camera source, or the stream ended"))
        return None

    def close(self, wait: float = 0.2) -> None:
        """Does not wait for a blocked open or read; the thread releases the capture when it returns."""
        self._stop.set()
        self.new.set()
        if wait:
            self._thread.join(timeout=wait)


class _LiveWorker:
    """Hands the reader's newest frame to `process`, at most once per `period`, on its own thread. A slow
    detector therefore skips frames and never works through a backlog."""

    def __init__(self, reader, prepare, process, period: float, name: str):
        self.reader, self._prepare, self._process, self._period = reader, prepare, process, period
        self.cancel = threading.Event()
        self.processed = 0
        self.loading_since: float | None = None
        self.detecting_since: float | None = None
        self.error: Exception | None = None
        self.thread = threading.Thread(target=self._run, name=name, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            self.loading_since = time.monotonic()
            self._prepare()
            self.loading_since = None
            due = time.monotonic()
            while not self.cancel.wait(max(0.0, due - time.monotonic())):
                self.reader.new.clear()  # before looking, so that no frame goes unnoticed
                item = self.reader.read()
                if item is None:
                    self.reader.new.wait(0.1)
                    continue
                started = self.detecting_since = time.monotonic()
                self._process(*item, self.cancel)
                item = self.detecting_since = None
                self.processed += 1
                due = max(due + self._period, started)  # an even rate, without catching up after a pause
        except Exception as exc:  # noqa: BLE001 - raised again by the next poll
            exc.__context__ = exc.__cause__ = None  # their tracebacks would keep the frame alive too
            self.error = exc.with_traceback(None)  # a traceback would keep the frame alive

    def stop(self, wait: float) -> None:
        """A worker loading or detecting is only waited for as long as `wait` says; an idle one ends at once."""
        self.cancel.set()
        self.reader.close(wait=min(wait, 0.2))
        self.thread.join(wait or (0 if self.loading_since or self.detecting_since else 0.2))


def _capture(source):
    _import_libraries()
    import cv2

    if str(source).startswith(("rtsp://", "rtsps://")):  # bound how long a dead address hangs
        return cv2.VideoCapture(source, cv2.CAP_FFMPEG, [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000,
                                                         cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000])
    return cv2.VideoCapture(source)


class CameraAdapter(SensorAdapter):
    adapter_name = "camera"
    adapter_version = "0.0.3"  # raise it with every change that moves the counts: the dashboard then says so

    def __init__(self, *a, detector=None, **kw):
        super().__init__(*a, **kw)
        self.masks = parse_zones(self.config.get("masks", []))
        self._blackout = Blackout()
        zones = parse_zones(self.config.get("zones", [{"name": "frame",
                                                       "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]]}]))
        self.tracker = Tracker(zones, min_hits=int(self.config.get("min_hits", 3)),
                               max_age_s=float(self.config.get("max_age_s", 5)),
                               hit_period_s=float(self.config.get("hit_period_s", 1.0 if self._is_live() else 0.0)))
        if not 0 <= self.tracker.hit_period_s < float("inf"):
            raise ValueError("hit_period_s must be a number of seconds, 0 or more")
        if lines := parse_lines(self.config.get("lines", [])):
            if self._only_motion():
                log.warning("%s: a camera that only looks for motion counts at no line", self.sensor_id)
                lines = []
            if {line.name for line in lines} & {z.name for z in zones}:
                raise ValueError("a line needs another name than a zone")
        self.tracker.lines.lines = lines
        self._detector = detector
        self._model_hash: str | None = None
        self._reader: _LiveReader | None = None
        self._worker: _LiveWorker | None = None
        self._retired: threading.Thread | None = None  # an abandoned worker still inside a detection
        self._load_lock = threading.Lock()  # an abandoned worker may still be loading the model
        self._fault: Exception | None = None  # found by a poll that had events to hand out: raised by the next
        self._file = None
        max_fps = float(self.config.get("max_fps", MAX_FPS))
        if not 0 < max_fps < float("inf"):
            raise ValueError("max_fps must be a number above 0")
        self._frame_period = 1 / max_fps
        checks = self.config.get("view_checks", [])
        if not isinstance(checks, list) or any(c not in CHECKS for c in checks):
            why = 'view_checks must be a list of "frozen", "blocked" and "moved", or [] for no check'
            log.error("%s: %s", self.sensor_id, why)  # the node logs only that a setting is wrong, not which
            raise ValueError(why)
        self._frozen = self._new_frozen()
        self._started = False  # once: from then on it is a person who starts it again or changes its zones
        self._view = self._new_view("start")
        self._view_errors = 0  # in a row
        self._view_told: tuple[str, float] | None = None  # the last report, and when (monotonic)
        self._view_untold: dict[str, tuple[float, float]] = {}  # a fault that could not be told yet: since, until
        self._look_at = 0.0  # monotonic
        self._look_failed: set[str] = set()  # logged once each
        self._lock = threading.Lock()  # tracker and event queue
        self._events: deque = deque(maxlen=MAX_QUEUED)
        self._last: list = []  # see `last_events`
        self._coverage = Coverage(self.masks)
        self._boxes: list = []  # the latest frame's detections for the sidecar, masked ones left out
        self._dropped = 0
        self._preview_lock = threading.Lock()  # no preview may be written once the camera has closed
        self._preview_error: str | None = None
        self._frames_seen = 0
        self._last_frame_at: datetime | None = None
        self._opened_at: datetime | None = None
        self._last_preview: datetime | None = None
        self._attempts = 0  # consecutive failures, for reconnect backoff
        self._retry_from: datetime | None = None

    @property
    def fault_pending(self) -> bool:
        return self._fault is not None

    def capabilities(self) -> Capabilities:
        kinds = ("motion.detected",) if self._only_motion() else (
            "person.entered", "person.exited", "vehicle.entered", "vehicle.exited")
        return Capabilities(tuple(f"vision.{k}" for k in kinds), timestamp_precision_ms=200.0,
                            requires_hardware=True, notes="no identity, plates or faces")

    def _only_motion(self) -> bool:
        return self.config.get("detector") == "motion"

    @property
    def remote_settings(self) -> frozenset[str]:
        return frozenset({"zones"} if self._only_motion() else {"zones", "lines"})

    def check_remote(self, key, value):
        if key not in self.remote_settings:
            raise ValueError(f"{key} cannot be changed remotely")
        (parse_lines if key == "lines" else parse_zones)(value)

    def apply_remote(self, key, value):
        self.check_remote(key, value)
        if key == "lines":
            with self._lock:
                self._queue(self.tracker.settle())  # what was seen until now belongs to the lines of until now
                self.tracker.lines.lines = parse_lines(value)
            if self._started:  # else `start` does it
                self._look_for_hidden_lines()
            return
        # Masked zones stay, and stay first: the tracker picks the first zone that holds a track, so a pushed
        # zone covering a masked area never takes its activity. Tracks in a removed zone leave through the
        # usual debounce.
        with self._lock:  # not in the middle of a tracker update
            kept = [z for z in self.tracker.zones if z.name in self.protected_zones]
            zones = kept + [z for z in parse_zones(value) if z.name not in self.protected_zones]
            self._tell_tracker(*self.tracker.zones, *zones)
            self._queue(self.tracker.settle())  # what was seen until now belongs to the zones of until now
            self.tracker.zones = zones
        if self._view and self._started:  # not what is applied again at the start of the node
            self._view.accept()

    def _tell_tracker(self, *zones: Zone) -> None:
        """Which zones are protected, and whether the tracker may guess and follow by speed: not with one of them among
        `zones`, and not if nobody has told this camera which they are (an isolated one is not told)."""
        told = "protected_zones" in vars(self)
        self.tracker.protected = frozenset(self.protected_zones) if told else None
        hidden = [z for z in zones if z.name in self.protected_zones]
        self.tracker.guess = told and not hidden
        self.tracker.lines.hidden = self.masks + hidden if told else None
        self._coverage.hide(self.tracker.lines.hidden)

    def _look_for_hidden_lines(self) -> None:
        """Said here and nowhere else: a refusal, or a word to the server, could be used to feel for the masks."""
        with self._lock:
            self._tell_tracker(*self.tracker.zones)
            if self.tracker.lines.touches_hidden():
                log.warning("%s: a line touches a hidden place, or is above one: not everybody is counted there",
                            self.sensor_id)

    def settings_id(self) -> str | None:
        """What is counted depends on these: the detector, the model (by its content), the threshold, the frame rate
        and what it takes for a track. Zones, lines and masks are told apart from this."""
        t = self.tracker
        out = {"max_fps": 1 / self._frame_period, "min_hits": t.min_hits, "max_age_s": t.max_age_s,
               "hit_period_s": t.hit_period_s, "detector": "motion"}
        if not self._only_motion():
            if self._model_hash is None:
                with open(self.config["model"], "rb") as f:  # once: it is loaded once, too
                    self._model_hash = hashlib.file_digest(f, "sha256").hexdigest()
            out |= {"detector": "yolox", "model": self._model_hash,
                    "threshold": float(self.config.get("threshold", 0.35))}
        return fingerprint(out)

    def describe_zones(self):
        return [(z.name, [round(v, 4) for p in z.polygon for v in p]) for z in self.tracker.zones]

    def describe_lines(self):
        return [(line.name, [round(v, 4) for v in (*line.start, *line.end)]) for line in self.tracker.lines.lines]

    def _make_detector(self):
        if self._only_motion():
            return MotionDetector()
        return YoloxDetector(self.config["model"], threshold=float(self.config.get("threshold", 0.35)))

    def _is_live(self) -> bool:
        source = self.config["source"]
        return isinstance(source, int) or str(source).startswith(("/dev/", "rtsp://", "rtsps://"))

    def _new_frozen(self) -> Frozen | None:
        if "frozen" not in self.config.get("view_checks", []) or not self._is_live():
            return None
        return Frozen(REPEATS_STREAM if str(self.config["source"]).startswith(("rtsp://", "rtsps://")) else REPEATS)

    def _new_view(self, learned: str) -> View | None:
        checks = set(self.config.get("view_checks", [])) & {"blocked", "moved"}
        return View(checks, learned) if checks and self._is_live() else None

    def start(self) -> None:
        self._started = True
        self._look_for_hidden_lines()
        super().start()

    def _open(self) -> None:
        source = self.config["source"]
        if self._is_live():
            self._reader = _LiveReader(lambda: _capture(source))
            return
        cap = _capture(source)
        if not cap.isOpened():
            raise ConnectionError(Reason("cannot open camera source"))  # URL may embed credentials: not echoed
        self._file = cap

    def _read_file(self):
        ok, frame = self._file.read()
        if not ok:
            raise ConnectionError(Reason("end of video"))
        return frame

    def stop(self) -> None:
        """Blocks for up to 2.2 s per camera while a detection or a model load is under way."""
        self._close(wait=STOP_WAIT_S)
        self._fault = None
        self._frozen, self._view, self._view_told = self._new_frozen(), self._new_view("person"), None
        self._view_errors = 0
        self._view_untold.clear()
        with self._lock:
            self._events.clear()  # switched off: nothing is left over for a later start
            # but what was held back only until it was known whose it is
            self._last = [e for t in self.tracker.settle() if (e := self._event(t))]
            for t in self.tracker.tracks:
                t.walk = None
            self.tracker.faults = 0  # a later start is a new try
            self._coverage.clear()
            self._boxes = []
        super().stop()

    def last_events(self) -> list:
        last, self._last = self._last, []
        return last

    def _close(self, wait: float = 0.0) -> None:
        """`poll` closes without waiting; only `stop` gives the threads time to finish."""
        worker, self._worker = self._worker, None
        if worker:
            worker.stop(wait)
            # one still loading ends without detecting; its successor waits for the load
            if worker.thread.is_alive() and not worker.loading_since:
                self._retired = worker.thread
        elif self._reader:
            self._reader.close(wait=min(wait, 0.2))
        if self._file:
            self._file.release()
        self._reader = self._file = None
        self._last_frame_at = self._opened_at = None  # a reopened stream gets a fresh grace period
        self._frames_seen = 0
        with self._preview_lock:  # after any write under way, so that its error cannot outlive this camera
            self._preview_error = None
            if path := self.config.get("preview_path"):  # do not leave a picture of the property behind
                for leftover in (path, f"{path}.tmp", f"{path}{SIDECAR}", f"{path}{SIDECAR}.tmp"):
                    try:
                        os.remove(leftover)
                    except FileNotFoundError:
                        pass

    def poll(self, now: datetime):
        if self._detector is None and not self._is_live():
            self._detector = self._make_detector()
        if self._fault:
            fault, self._fault = self._fault, None
            raise fault  # what is queued waits for the poll after this one
        events = self._collect()
        try:
            self._advance(now)
        except Exception as exc:
            events += self._collect()
            if not events:
                raise
            exc.__context__ = exc.__cause__ = None
            self._fault = exc.with_traceback(None)
        else:
            events += self._collect()  # a file's frame was processed just now
            # while the supervisor waits to see whether a fault is over, an event would mean that it is
            if events or not self.health.consecutive_failures:
                events += self._view_report(now)
        self.health.events_emitted += len(events)
        return events

    def _view_report(self, now: datetime) -> list:
        """What the view is like now, on a change and once an hour. With no zone, and nothing but the word and a time:
        a number about the picture would be one about the scene. A stamp in the past could come before a report that was
        already sent, so the report says how long it has been so. Only a fault that nobody was told of, because it was
        over before the next report was due, is stamped with its end."""
        said, clock, told = self._view and self._view.said, time.monotonic(), self._view_told
        if not said:
            return []
        view, since, learned = said
        untold = self._view_untold
        for fault, (began, ended) in untold.items():
            untold[fault] = began, min(ended, max(began, since)) if fault != view else ended
        if view in FAULTS and told and view != told[0]:
            untold[view] = since, clock
        if told and not learned and clock - told[1] < (
                VIEW_TOLD_S if view == told[0] and not untold else VIEW_AGAIN_S):
            return []
        untold.pop(view, None)
        # a fault that began and ended since the last report goes first, stamped with its end, after which nothing
        # was sent yet
        tell = [(clock - ended, fault, ended - began, None)
                for fault, (began, ended) in sorted(untold.items(), key=lambda f: f[1][1])]
        tell.append((0.0, view, clock - since, learned))
        untold.clear()
        self._view_told = view, clock
        if learned:
            self._view.told()
        from signalweave_events import make_event

        return [make_event(
            sensor_id=self.sensor_id, node_id=self.node_id, event_type="sensor.view",
            when=now - timedelta(seconds=ago),
            adapter=self.adapter_name, adapter_version=self.adapter_version, stage="normalized",
            retention_category="standard", privacy_class="sensitive",
            metadata={"view": what, "for_s": round(min(max(lasted, 0.0), 86400.0)),
                      **({"learned": how} if how else {})}) for ago, what, lasted, how in tell]

    def _collect(self) -> list:
        with self._lock:
            events = list(self._events)
            self._events.clear()
        if self._dropped:
            self.health.resource["events_dropped"] = float(self._dropped)
        return events

    def _advance(self, now: datetime) -> None:
        """Opens the source when due and raises what is wrong with it. A file is also read and processed here."""
        if self._reader is None and self._file is None:
            if self._retired and self._retired.is_alive():  # never two detections side by side
                raise TimeoutError(Reason("the last detection has not returned"))
            if self._attempts:
                self._retry_from = not_after(self._retry_from, now)
                if seconds_since(now, self._retry_from) < min(5 * 2 ** (self._attempts - 1), 60):
                    raise ConnectionError(Reason("waiting to reconnect"))
        worker = self._worker
        if worker and not worker.error:  # neither can be interrupted, so the camera is not closed
            if (since := worker.detecting_since) and time.monotonic() - since > STUCK_S:
                raise TimeoutError(Reason("the detector is stuck"))
            if (since := worker.loading_since) and time.monotonic() - since > STUCK_S:
                raise TimeoutError(Reason("the detector is still loading"))
        frame = None
        try:
            if self._reader is None and self._file is None:
                self._open()
                self._opened_at = now
            if self._file:
                frame = self._read_file()
            else:
                if self._worker is None:
                    self._worker = _LiveWorker(self._reader, self._load_detector, self._process,
                                               self._frame_period, f"camera-{self.sensor_id}")
                self._check_live(now)
        except Exception:
            self._close()
            self._attempts, self._retry_from = min(self._attempts + 1, 10), now
            raise
        if frame is not None:
            self._attempts, self._last_frame_at = 0, now
            self._process(frame, now)
        elif self._frozen and self._frozen.stuck:  # opened again or not: only new pictures end it
            raise PictureFrozen("the camera keeps sending the same picture")  # detection goes on
        elif self._preview_error:
            raise OSError(Reason(f"preview not written ({self._preview_error})"))  # detection goes on

    def _check_live(self, now: datetime) -> None:
        worker = self._worker
        if worker.error:
            raise worker.error
        if worker.processed:
            self._attempts = 0
        # judged on frames received, not processed: a slow detector is not a silent camera
        if self._reader.received != self._frames_seen:
            self._frames_seen, self._last_frame_at = self._reader.received, now
            return
        self._opened_at = not_after(self._opened_at, now)
        self._last_frame_at = not_after(self._last_frame_at, now)
        if seconds_since(now, self._last_frame_at or self._opened_at) > FRAME_STALE_S:
            raise TimeoutError(Reason("camera stopped delivering frames"))

    def _load_detector(self) -> None:
        _import_libraries()
        with self._load_lock:
            if self._detector is None:
                self._detector = self._make_detector()

    def _process(self, frame, when: datetime, cancel: threading.Event | None = None) -> None:
        masked = self._blackout(frame, self.masks)
        if (self._frozen or self._view) and (late := (clock := time.monotonic()) - self._look_at) >= 0:
            # an even rate, whatever that of the pictures is, without catching up after a pause
            self._look_at = (self._look_at if late <= 2 * PERIOD_S else clock) + PERIOD_S
            self._look(masked)
        # a file is processed a frame a tick, however long the tick: its frames count, they are not timed
        timed = getattr(self._detector, "wants_time", False) and self._is_live()
        detections = self._detector.detect(masked, when=when) if timed else self._detector.detect(masked)
        with self._lock:
            if cancel and cancel.is_set():  # closed while detecting: the result belongs to nothing
                return
            before = {id(t): t.confirmed for t in self.tracker.tracks}
            old = list(self.tracker.tracks)
            self._tell_tracker(*self.tracker.zones)
            hidden = self.tracker.lines.hidden
            if hidden is not None and getattr(masked, "ndim", 0) == 3 and masked.shape[2] == 3:
                detections = [
                    replace(d, clothing=clothing_colors(masked, d.box))
                    if d.kind == "person" and not box_masked(hidden, d.box) else d for d in detections
                ]
            transitions = self.tracker.update(detections, when)
            alive = {id(t) for t in self.tracker.tracks}
            self._coverage.observe(
                self.tracker.tracks, [t for t in old if id(t) not in alive], when,
                [t for t in self.tracker.tracks if t.confirmed and not before.get(id(t), False)])
            hidden = self.tracker.lines.hidden  # None: not told which zones are masked, so that each may be one
            self._boxes = [] if hidden is None else [
                (d.kind, d.box) for d in detections if not box_masked(hidden, d.box)][:MAX_BOXES]
            self._queue(transitions)
        self._write_preview(masked, when, cancel)

    def _queue(self, transitions: list[Transition]) -> None:
        for t in transitions:
            if e := self._event(t):
                if len(self._events) == self._events.maxlen:
                    self._dropped += 1
                    if self._dropped == 1:
                        log.warning("%s: event queue full, dropping the oldest", self.sensor_id)
                self._events.append(e)

    def _look(self, masked) -> None:
        """A check must never stop the counting. One that fails says nothing, so it ends a fault too."""
        hidden = self.masks + [z for z in self.tracker.zones if z.name in self.protected_zones]
        if self._frozen:
            try:
                self._frozen.sample(masked, hidden)
            except Exception as exc:  # noqa: BLE001 - the class only
                self._frozen = self._new_frozen()
                self._look_broke("a frozen picture", exc)
        if view := self._view:
            now = time.monotonic()
            try:
                view.sample(masked, hidden, now)
                self._view_errors = 0
            except Exception as exc:  # noqa: BLE001 - the class only
                # one error must not make a camera that was moved right again: what it is compared with is kept
                self._view_errors += 1
                if self._view_errors == VIEW_ERRORS:
                    self._view = View(view.checks, "error")
                    self._view.said = "not_checked", now, None
                self._look_broke("a camera that is blocked or was moved", exc)

    def _look_broke(self, check: str, exc: Exception) -> None:
        if check not in self._look_failed:
            self._look_failed.add(check)
            log.warning("%s: the check for %s failed: %s", self.sensor_id, check, type(exc).__name__)

    def _event(self, t: Transition):
        from signalweave_events import make_event

        track, view = t.track, t.view
        sure = round(min(1.0, view.score), 3)
        if track.kind == "motion":
            if t.action != "entered":
                return None
            event_type = "vision.motion.detected"
            x1, y1, x2, y2 = view.box
            meta = {"area_fraction": round((x2 - x1) * (y2 - y1), 4)}
        elif t.action.startswith("crossed_"):  # which line, which way and when: nothing that leads to a visit
            # (the score of the sighting would: "entered" and "exited" may have the very same one)
            event_type, meta, sure = f"vision.{track.kind}.{t.action}", {}, 1.0
        else:
            event_type = f"vision.{track.kind}.{t.action}"
            meta = {"track_id": track.track_id, "direction": t.direction}
            if t.dwell_s is not None:
                meta["dwell_s"] = round(t.dwell_s, 1)
            if track.kind == "vehicle":
                meta |= {"category": view.category, "color": view.color}
            elif track.kind == "person" and view.clothing is not None:
                meta["upper_color"], meta["lower_color"] = view.clothing
            elif track.kind == "animal":
                meta["category"] = view.category
        return make_event(
            sensor_id=self.sensor_id, node_id=self.node_id, event_type=event_type, when=t.at,
            adapter=self.adapter_name, adapter_version=self.adapter_version, zone=t.zone,
            confidence=sure, stage="derived", privacy_class="sensitive",
            timestamp_uncertainty_ms=500.0, metadata=meta)

    def _write_preview(self, frame, now: datetime, cancel: threading.Event | None) -> None:
        path = self.config.get("preview_path")
        period = float(self.config.get("preview_period_s", 2))
        if not path or seconds_since(now, self._last_preview) < period:
            return
        import cv2

        small = cv2.resize(frame, (640, max(1, round(640 * frame.shape[0] / frame.shape[1]))))
        ok, jpg = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 70])
        if not ok:
            return
        with self._lock:
            side = {"version": 1, "boxes": [{"kind": k, "box": [round(min(1.0, max(0.0, v)), 3) for v in b]}
                                            for k, b in self._boxes],
                    **self._coverage.snapshot(now)}
        with self._preview_lock:
            if cancel and cancel.is_set():
                return
            try:  # atomic replace: only the latest masked frame ever exists on disk
                for target, data in ((f"{path}{SIDECAR}", json.dumps(side, separators=(",", ":")).encode()),
                                     (path, jpg.tobytes())):
                    tmp = f"{target}.tmp"
                    with open(tmp, "wb") as f:
                        f.write(data)
                    os.chmod(tmp, 0o640)
                    os.replace(tmp, target)
            except OSError as exc:
                if cancel is None:
                    raise
                self._preview_error = type(exc).__name__
                return
            self._preview_error, self._last_preview = None, now
