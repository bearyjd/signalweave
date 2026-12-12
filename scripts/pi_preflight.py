"""Read-only facts about a node, as markdown to paste into research/HARDWARE-BENCHMARKS.md notes.

    python scripts/pi_preflight.py

It lists what is present. It does NOT open a camera, record audio or video, receive or transmit radio,
or touch the network. It is not a benchmark: nothing here makes a feature `proven`.
"""
from __future__ import annotations

import glob
import os
import platform
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path


def run(*cmd: str, timeout: float = 10) -> str | None:
    """Output of a command, or None if it is missing or fails. Never raises."""
    if shutil.which(cmd[0]) is None:
        return None
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return (done.stdout or done.stderr).strip() or None


def read(path: str) -> str | None:
    try:
        return Path(path).read_text(errors="replace").replace("\0", "").strip()
    except OSError:
        return None


def throttled() -> str:
    raw = run("vcgencmd", "get_throttled")
    if raw is None or "=" not in raw:
        return "vcgencmd not available"
    flags = int(raw.split("=", 1)[1], 16)
    names = {0: "under-voltage now", 1: "frequency capped now", 2: "throttled now", 3: "soft temp limit now",
             16: "under-voltage since boot", 17: "frequency capped since boot", 18: "throttled since boot",
             19: "soft temp limit since boot"}
    hit = [name for bit, name in names.items() if flags & (1 << bit)]
    return f"{raw} ({', '.join(hit) if hit else 'no flags set'})"


def memory_mb() -> str:
    for line in (read("/proc/meminfo") or "").splitlines():
        if line.startswith("MemTotal:"):
            return f"{int(line.split()[1]) // 1024} MB"
    return "unknown"


def rows() -> list[tuple[str, str]]:
    disk = shutil.disk_usage(".")
    usb = run("lsusb")
    return [
        ("Checked at (UTC)", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
        ("Board", read("/proc/device-tree/model") or "not a device-tree board (probably a PC)"),
        ("OS / kernel / arch", f"{platform.platform()} / {platform.release()} / {platform.machine()}"),
        ("Page size (16K on Pi 5 kernels by default)", str(os.sysconf("SC_PAGE_SIZE"))),
        ("Python", platform.python_version()),
        ("Memory", memory_mb()),
        ("Free disk here", f"{disk.free // 2**30} GiB of {disk.total // 2**30} GiB"),
        ("CPU temperature", run("vcgencmd", "measure_temp") or "vcgencmd not available"),
        ("Throttling (B9)", throttled()),
        ("Video devices (existence only)", ", ".join(sorted(glob.glob("/dev/video*"))) or "none"),
        ("Stable device names",
         ", ".join(sorted(glob.glob("/dev/signalweave/*"))) or "none (udev rules not installed)"),
        ("USB devices", usb.replace("\n", "; ") if usb else "lsusb not available"),
        ("gpsd running (B7)", "yes" if run("pgrep", "-x", "gpsd") else "no"),
        ("chrony tracking (B7)", (run("chronyc", "tracking") or "chronyc not available").split("\n")[0]),
        ("bladeRF probe (B1)", run("bladeRF-cli", "-p") or "bladeRF-cli not available or no device"),
        ("Container engine", next((e for e in ("podman", "docker") if shutil.which(e)), "none")),
    ]


def main() -> None:
    print("| Fact | Value |\n|---|---|")
    for name, value in rows():
        print(f"| {name} | {value.replace('|', '/')} |")
    print("\nRead-only probe; not a benchmark. Record real results in research/HARDWARE-BENCHMARKS.md.")


if __name__ == "__main__":
    main()
