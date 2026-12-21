"""Opt-in, local diagnostics for a camera or gpsd. No previews, coordinates or persistent scene data."""
from __future__ import annotations

import argparse
import json
import math
import socket
import subprocess
import time
import tomllib
from pathlib import Path


def gps_status(seconds):
    result = {"gpsd": False, "fix": "unknown", "pps_device": Path("/dev/pps0").exists(),
              "clock_synchronized": None, "first_fix_s": None}
    try:
        cmd = ["timedatectl", "show", "--property=NTPSynchronized", "--value"]
        sync = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=3).stdout.strip()
        if sync in {"yes", "no"}:
            result["clock_synchronized"] = sync == "yes"
    except (OSError, subprocess.SubprocessError):
        pass
    started = time.monotonic()
    try:
        with socket.create_connection(("127.0.0.1", 2947), timeout=2) as sock:
            sock.sendall(b'?WATCH={"enable":true,"json":true};\n')
            with sock.makefile("rb") as stream:
                while (left := seconds - (time.monotonic() - started)) > 0:
                    sock.settimeout(left)
                    line = stream.readline(16384)
                    if not line or not line.endswith(b"\n"):
                        break
                    data = json.loads(line)
                    if not isinstance(data, dict):
                        break
                    if data.get("class") in {"VERSION", "WATCH", "TPV"}:
                        result["gpsd"] = True
                    if data.get("class") == "TPV":
                        mode = data.get("mode")
                        if type(mode) is int and mode in (1, 2, 3):
                            result["fix"] = {1: "none", 2: "2d", 3: "3d"}[mode]
                            if mode > 1:
                                result["first_fix_s"] = round(time.monotonic() - started, 2)
                                break
    except (OSError, ValueError):
        pass
    return result


def scene(frame, masks):
    """Coarse, transient local contrast after masking. Exclude mask edges from the comparison."""
    import cv2
    import numpy as np
    from signalweave_adapter_vision.zones import apply_masks

    def shrink(image):
        return cv2.resize(image, (64, 48), interpolation=cv2.INTER_AREA).astype(np.float32)

    valid = shrink(apply_masks(np.full_like(frame, 255), masks))[:, :, 0] == 255
    gray = shrink(cv2.cvtColor(apply_masks(frame, masks), cv2.COLOR_BGR2GRAY))
    valid = cv2.erode(valid.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
    contrast = gray - cv2.GaussianBlur(gray, (5, 5), 0)
    contrast[~valid] = 0
    if valid.mean() < 0.35 or contrast.std() < 3:
        return None
    return contrast


def compare(reference, current):
    import cv2
    if reference is None or current is None:
        return "uncertain"
    (x, y), response = cv2.phaseCorrelate(reference, current)
    if not all(map(math.isfinite, (x, y, response))) or response < 0.45:
        return "uncertain"
    return "review" if math.hypot(x, y) >= 1.5 else "stable"


def camera_status(config, sensor, seconds):
    import cv2
    from signalweave_adapter_vision.zones import parse_zones
    with config.open("rb") as f:
        rows = [a for a in tomllib.load(f)["adapter"] if a["id"] == sensor and a["type"] == "camera"]
    if len(rows) != 1:
        raise ValueError("select an approved camera")
    masks = parse_zones(rows[0].get("masks", []))
    source = rows[0]["source"]
    if type(source) is not int or source < 0:
        import re
        if not isinstance(source, str) or not re.fullmatch(r"/dev/video[0-9]+", source):
            raise ValueError("local video device required")
    capture = cv2.VideoCapture(source)
    try:
        end = time.monotonic() + seconds
        reference = None
        counts = {"stable": 0, "review": 0, "uncertain": 0}
        while time.monotonic() < end:
            ok, frame = capture.read()
            if not ok:
                raise RuntimeError("camera read failed")
            current = scene(frame, masks)
            if reference is None and current is not None:
                reference = current
            else:
                counts[compare(reference, current)] += 1
        return {**counts, "verify_zones": not counts["stable"] or bool(counts["review"] or counts["uncertain"])}
    finally:
        capture.release()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", choices=("gps", "camera"))
    parser.add_argument("--config", type=Path)
    parser.add_argument("--sensor", default="cam")
    parser.add_argument("--seconds", type=int, default=10)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 3600 or (args.input == "camera" and not args.config):
        parser.error("use 1 to 3600 seconds and supply the approved config for a camera")
    try:
        result = (gps_status(args.seconds) if args.input == "gps"
                  else camera_status(args.config, args.sensor, args.seconds))
    except Exception as exc:
        parser.exit(1, f"Input check failed ({type(exc).__name__})\n")
    print(json.dumps(result))
