"""Detectors return normalised boxes. None of them identifies who or which vehicle: no faces,
plates or embeddings are computed."""
from __future__ import annotations

from dataclasses import dataclass

from signalweave_sdk import seconds_since

# COCO class id -> (event kind, category)
COCO = {0: ("person", None), 1: ("vehicle", "bicycle"), 2: ("vehicle", "car"),
        3: ("vehicle", "motorcycle"), 5: ("vehicle", "bus"), 7: ("vehicle", "truck"),
        14: ("animal", "bird"), 15: ("animal", "cat"), 16: ("animal", "dog"),
        24: ("package", None), 28: ("package", None)}  # backpack/suitcase: a weak stand-in


@dataclass(frozen=True)
class Detection:
    kind: str  # person | vehicle | animal | package | motion
    box: tuple[float, float, float, float]  # x1, y1, x2, y2 in 0..1
    score: float
    category: str | None = None
    color: str | None = None
    clothing: tuple[str, str] | None = None


def clothing_colors(frame, box) -> tuple[str, str]:
    """Experimental upper/lower estimates. Skip the head, shoes and noisy dark regions."""
    import numpy as np

    h, w = frame.shape[:2]
    x, y, right, bottom = box
    height = bottom - y
    if height * h < 32 or (right - x) * w < 12:
        return "unknown", "unknown"

    def sample(start, end):
        top, base = y + height * start, y + height * end
        region = frame[int(top * h):int(base * h), int(x * w):int(right * w)]
        if not region.size or np.median(region[::3, ::3].max(axis=2)) < 35:
            return "unknown"
        return dominant_color(frame, (x, top, right, base))

    return sample(0.2, 0.55), sample(0.56, 0.92)


def dominant_color(frame, box) -> str:
    """Coarse colour of the central part of a box. Experimental: lighting dominates."""
    import cv2
    import numpy as np

    h, w = frame.shape[:2]
    x1, y1, x2, y2 = box
    dx, dy = (x2 - x1) * 0.25, (y2 - y1) * 0.25
    crop = frame[int((y1 + dy) * h):int((y2 - dy) * h), int((x1 + dx) * w):int((x2 - dx) * w)]
    if crop.size == 0:
        return "unknown"
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV).reshape(-1, 3)
    hue, sat, val = (float(np.median(hsv[:, i])) for i in range(3))
    if val < 50:
        return "black"
    if sat < 40:
        return "white" if val > 190 else "silver" if val > 130 else "gray"
    for limit, name in ((10, "red"), (22, "orange"), (35, "yellow"), (85, "green"), (130, "blue"),
                        (160, "purple")):
        if hue <= limit:
            return name
    return "red"


class MotionDetector:
    """Background subtraction. No object classes, so it only yields motion boxes.

    The background model learns by time, not by frame: `history_s` (once 200 frames at a frame a second) is how
    long it takes to forget, and the first `warmup_s` seconds report nothing. Pass `when` (the frame's time) to
    `detect`; without it every call counts as one second, as before live sources ran faster than a tick."""

    wants_time = True  # the camera passes the frame's time as `when`

    def __init__(self, min_area: float = 0.005, history_s: float = 200.0, warmup_s: float = 10.0):
        import cv2

        self.min_area, self.history_s, self.warmup_s = min_area, history_s, warmup_s
        self._bg = cv2.createBackgroundSubtractorMOG2(history=int(history_s), detectShadows=True)
        self._age = 0.0  # seconds of video seen
        self._last = None

    def _learning_rate(self, when) -> float:
        """MOG2's own schedule (1 / min(2n, history) for frame n) with n counted in seconds, applied over the
        time since the previous frame. Identical to MOG2's default at one frame a second."""
        if self._last is None:
            self._last = when if when is not None else True
            return -1.0  # the first frame: MOG2 decides
        dt = 1.0 if when is None else seconds_since(when, self._last)
        if not 0 <= dt < float("inf"):
            dt = 0.0  # a clock that stepped back
        if when is not None:
            self._last = when
        self._age += dt
        per_second = 1.0 / min(2.0 * (self._age + 1.0), self.history_s)
        return 1.0 - (1.0 - per_second) ** dt

    def detect(self, frame, when=None) -> list[Detection]:
        import cv2

        mask = self._bg.apply(frame, learningRate=self._learning_rate(when))
        if self._age < self.warmup_s:
            return []
        _, mask = cv2.threshold(mask, 200, 255, cv2.THRESH_BINARY)  # drop shadow pixels
        mask = cv2.dilate(mask, None, iterations=2)
        h, w = mask.shape
        out = []
        for c in cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
            x, y, bw, bh = cv2.boundingRect(c)
            area = bw * bh / (w * h)
            if area >= self.min_area:
                out.append(Detection("motion", (x / w, y / h, (x + bw) / w, (y + bh) / h), min(1.0, area * 10)))
        return out


class YoloxDetector:
    """YOLOX ONNX export (tested with yolox_nano.onnx, Apache-2.0). See scripts/fetch_model.py."""

    def __init__(self, model_path: str, *, threshold: float = 0.35, nms: float = 0.45, threads: int = 0):
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        # Left to spin, idle threads burn CPU between frames: see docs/HARDWARE.md for the measured cost.
        opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self._session = ort.InferenceSession(model_path, opts, providers=["CPUExecutionProvider"])
        inp = self._session.get_inputs()[0]
        self._name, self._size = inp.name, (inp.shape[2], inp.shape[3])
        self.threshold, self.nms = threshold, nms

    def detect(self, frame) -> list[Detection]:
        import cv2
        import numpy as np

        H, W = self._size
        h, w = frame.shape[:2]
        r = min(H / h, W / w)
        canvas = np.full((H, W, 3), 114, np.uint8)
        canvas[: int(h * r), : int(w * r)] = cv2.resize(frame, (int(w * r), int(h * r)))
        blob = canvas.transpose(2, 0, 1)[None].astype(np.float32)
        raw = self._session.run(None, {self._name: blob})[0][0]
        grids, strides = [], []
        for s in (8, 16, 32):
            gx, gy = np.meshgrid(np.arange(W // s), np.arange(H // s))
            grids.append(np.stack((gx, gy), 2).reshape(-1, 2))
            strides.append(np.full((grids[-1].shape[0], 1), s))
        grid, stride = np.concatenate(grids), np.concatenate(strides)
        xy = (raw[:, :2] + grid) * stride
        wh = np.exp(np.minimum(raw[:, 2:4], 10)) * stride
        scores = raw[:, 4:5] * raw[:, 5:]
        cls = scores.argmax(1)
        conf = scores[np.arange(len(cls)), cls]
        keep = (conf >= self.threshold) & np.isin(cls, list(COCO))
        boxes = np.concatenate((xy - wh / 2, wh), 1)[keep] / r
        conf, cls = conf[keep], cls[keep]
        if not len(boxes):
            return []
        # NMS per event kind, so one car reported as both "car" and "truck" counts once
        kinds = [COCO[c][0] for c in cls]
        out = []
        for kind in set(kinds):
            idx = [i for i, k in enumerate(kinds) if k == kind]
            for j in np.array(cv2.dnn.NMSBoxes(boxes[idx].tolist(), conf[idx].tolist(),
                                               self.threshold, self.nms)).reshape(-1):
                i = idx[j]
                x, y, bw, bh = boxes[i]
                box = (max(0.0, float(x) / w), max(0.0, float(y) / h),
                       min(1.0, float(x + bw) / w), min(1.0, float(y + bh) / h))
                if box[2] <= box[0] or box[3] <= box[1]:
                    continue  # it begins at the edge or beyond: nothing of it is in the picture
                color = dominant_color(frame, box) if kind == "vehicle" else None
                out.append(Detection(kind, box, float(conf[i]), COCO[int(cls[i])][1], color))
        return out
