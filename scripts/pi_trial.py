"""Supervise an explicit local Pi sensor rehearsal. Discard events in memory and record only aggregate diagnostics."""
from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import re
import resource
import shutil
import subprocess
import time
import tomllib
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path


def safeguards(temp, flags, free, age):
    if not 0 < temp < 80000 or flags or free < 2 * 1024**3 or not 0 <= age <= 30:
        raise RuntimeError("thermal, power, disk or monitoring limit")


def check(path, age):
    temp = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text())
    flags = subprocess.check_output(["vcgencmd", "get_throttled"], timeout=3, text=True).strip()
    if not flags.startswith("throttled="):
        raise RuntimeError("missing throttle status")
    free = shutil.disk_usage(path).free
    safeguards(temp, int(flags.split("=")[1], 16), free, age)
    return {"temp_c": temp / 1000, "free_mib": free // 2**20, "throttled": 0}


def camera_spec(config, sensor):
    cameras = [a for a in config["adapter"] if a["type"] == "camera" and a["id"] == sensor]
    if len(cameras) != 1:
        raise ValueError("one approved local camera required")
    camera = cameras[0]
    if not re.fullmatch(r"/dev/video[0-9]+", str(camera.get("source"))) or camera.get("detector") != "yolox":
        raise ValueError("local YOLOX camera required")
    if not Path(camera["model"]).is_absolute() or "preview_path" in camera:
        raise ValueError("use a local model without preview")
    return {k: camera[k] for k in ("source", "model", "detector", "masks", "zones", "max_fps") if k in camera}


def collect(pipe, camera, rate):
    from signalweave_adapter_gps.gpsd import GpsdGps
    from signalweave_adapter_sdr.spectrum import SpectrumAdapter

    radio = {"source": "soapy", "driver": "driver=bladerf", "period_s": 30,
             "bands": [{"name": "ism_915", "center_hz": 915e6, "sample_rate": rate * 1e6}]}
    sensors = {"gps": GpsdGps("trial-gps", "trial", {"host": "127.0.0.1", "period_s": 30}),
               "sdr": SpectrumAdapter("trial-sdr", "trial", radio)}
    if camera:
        from signalweave_adapter_vision.camera import CameraAdapter
        sensors["cam"] = CameraAdapter("trial-cam", "trial", camera)
    counts = {key: 0 for key in sensors}
    peak_ms = {key: 0.0 for key in sensors}
    with ExitStack() as stack:
        for adapter in sensors.values():
            stack.callback(adapter.stop)
            adapter.start()
        while not pipe.poll():
            started = time.monotonic()
            for key, adapter in sensors.items():
                before = time.monotonic()
                events = adapter.poll(datetime.now(timezone.utc))
                peak_ms[key] = max(peak_ms[key], round((time.monotonic() - before) * 1000, 3))
                counts[key] += len(events)
                if any(set(e.quality["flags"]) & {"rate_corrected", "overflow", "rate_suspect"} for e in events):
                    raise RuntimeError("radio quality gate")
                del events
                if adapter.health.resource.get("events_dropped", 0):
                    raise RuntimeError("queue loss")
            frames = sensors["cam"]._frames_seen if camera else None
            pipe.send({"counts": counts, "max_poll_ms": peak_ms, "received_frames": frames,
                       "max_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, "queue_losses": 0})
            pipe.poll(max(0, 1 - (time.monotonic() - started)))


def require_supervisor(path):
    if path is not None and not 0 <= time.time() - path.stat().st_mtime <= 150:
        raise RuntimeError("workstation heartbeat missing")


def run(out, seconds, camera, rate, heartbeat=None):
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=collect, args=(child, camera, rate), daemon=True)
    with out.open("x") as log:
        start = last_check = last_poll = time.monotonic()
        require_supervisor(heartbeat)
        check(out.parent, 0)
        process.start()
        child.close()
        previous = {}
        try:
            while True:
                time.sleep(min(5, max(0, seconds - (time.monotonic() - start))))
                now = time.monotonic()
                require_supervisor(heartbeat)
                status = check(out.parent, now - last_check)
                last_check = now
                if not process.is_alive():
                    raise RuntimeError("sensor worker exited")
                while parent.poll():
                    sample = parent.recv()
                    last_poll = time.monotonic()
                if now - last_poll > 20:
                    raise RuntimeError("sensor worker stalled")
                if last_poll == start:
                    continue
                elapsed = now - start
                status.update(sample, elapsed_s=round(elapsed, 2), at=datetime.now(timezone.utc).isoformat().replace(
                    "+00:00", "Z"))
                for name in ("sdr", "gps", "cam"):
                    if name == "cam" and not camera:
                        continue
                    value = sample["received_frames"] if name == "cam" else sample["counts"][name]
                    count, changed = previous.get(name, (0, start))
                    if value > count:
                        previous[name] = value, now
                    elif now - changed > 100:
                        raise RuntimeError("no input progress")
                print(json.dumps(status), file=log, flush=True)
                if elapsed >= seconds:
                    if len(previous) != (3 if camera else 2):
                        raise RuntimeError("missing input")
                    break
        finally:
            if process.is_alive():
                parent.send("stop")
            process.join(5)
            if process.is_alive():
                process.kill()
                process.join(5)
            parent.close()
        if process.exitcode != 0:
            raise RuntimeError("unclean worker shutdown")
        print(json.dumps({"completed": True, "seconds": seconds}), file=log, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seconds", type=int, required=True)
    parser.add_argument("--msps", type=int, choices=(1, 2, 5), required=True)
    parser.add_argument("--camera-config", type=Path)
    parser.add_argument("--sensor", default="cam")
    parser.add_argument("--heartbeat", type=Path, help="stop if supervisor file is older than 150 seconds")
    args = parser.parse_args()
    if not 120 <= args.seconds <= 72 * 3600:
        parser.error("duration outside 120 seconds to 72 hours")
    os.umask(0o077)
    spec = None
    if args.camera_config:
        with args.camera_config.open("rb") as f:
            spec = camera_spec(tomllib.load(f), args.sensor)
    run(args.out, args.seconds, spec, args.msps, args.heartbeat)
