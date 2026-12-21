"""Read-only facts about a node, as markdown to paste into research/HARDWARE-BENCHMARKS.md notes.

    python scripts/pi_preflight.py

It lists what is present. It does NOT open a camera, record audio or video, receive or transmit radio,
or touch the network. It is not a benchmark: nothing here makes a feature `proven`. The one command that
could look like a change is `sudo -n true`, which never prompts and changes nothing: it only shows whether
sudo would ask for a password.
"""
from __future__ import annotations

import ctypes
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


def landlock() -> str:
    """Whether isolated plugins (ADR-0011) can run here. Asks the kernel for its Landlock version; changes nothing."""
    if platform.system() != "Linux":
        return "not Linux: isolated plugins unsupported"
    try:
        abi = ctypes.CDLL(None, use_errno=True).syscall(444, None, 0, 1)  # landlock_create_ruleset(.., VERSION)
    except (OSError, AttributeError):
        abi = -1
    if abi >= 6:
        return f"available (ABI {abi}): isolated plugins can run"
    if abi >= 1:
        return (f"ABI {abi}, below the 6 that isolated plugins need (Linux 6.12 or later): they will refuse to start "
                "unless `require` is shortened, which leaves the edge open to a signal from a plugin (ADR-0011)")
    return "NOT available in this kernel: isolated plugins will refuse to start (ADR-0011)"


def seccomp() -> str:
    line = next((x for x in (read("/proc/self/status") or "").splitlines() if x.startswith("Seccomp:")), None)
    return "available" if line else "not reported by this kernel"


def sudo() -> str:
    if shutil.which("sudo") is None:
        return "sudo is not installed"
    try:
        done = subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return "no password needed" if done.returncode == 0 else "needs a password (installs must be run by you)"


def supply() -> str:
    """The power supply the Pi negotiated (Pi 5): `max_current` in mA and the 5 V rail, both read-only."""
    raw = None
    try:
        raw = Path("/proc/device-tree/chosen/power/max_current").read_bytes()
    except OSError:
        pass
    ma = f"{int.from_bytes(raw, 'big')} mA" if raw and len(raw) == 4 else "an unreported current"
    rail = (run("vcgencmd", "pmic_read_adc", "EXT5V_V") or "").strip()
    volts = rail.split("=")[-1] if "=" in rail else "not reported"
    return f"supply allows {ma}; 5 V input {volts} (27 W supply = 5000 mA)"


def displays() -> str:
    out = []
    for status in sorted(glob.glob("/sys/class/drm/card*-HDMI-A-*/status")):
        base = status.rsplit("/", 1)[0]
        state = read(status) or "unknown"
        modes = (read(base + "/modes") or "").splitlines()[:2]
        out.append(f"{base.rsplit('/', 1)[1].split('-', 1)[1]}: {state}" + (f" ({', '.join(modes)})" if modes else ""))
    return "; ".join(out) or "no HDMI connectors listed"


def tools() -> str:
    names = ("gpsd", "chronyc", "bladeRF-cli", "SoapySDRUtil", "v4l2-ctl", "lsusb", "python3")
    have = [n for n in names if shutil.which(n) or (n == "gpsd" and Path("/usr/sbin/gpsd").exists())]
    missing = [n for n in names if n not in have]
    return f"present: {', '.join(have) or 'none'}; missing: {', '.join(missing) or 'none'}"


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
        ("Boot media", run("findmnt", "-no", "SOURCE", "/") or "unknown"),
        ("Security modules (LSM)", read("/sys/kernel/security/lsm") or "not readable"),
        ("Landlock (isolated plugins)", landlock()),
        ("Seccomp", seccomp()),
        ("sudo", sudo()),
        ("Power supply", supply()),
        ("HDMI displays", displays()),
        ("USB devices", usb.replace("\n", "; ") if usb else "lsusb not available"),
        ("USB speeds (480M = USB 2, 5000M = USB 3)",
         "; ".join(x.strip() for x in (run("lsusb", "-t") or "lsusb not available").splitlines()
                   if "root_hub" not in x) or "nothing attached"),
        ("Serial devices (GPS)", ", ".join(sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))) or "none"),
        ("Tools", tools()),
        ("gpsd running (B7)", "yes" if run("pgrep", "-x", "gpsd") else "no"),
        ("chrony tracking (B7)", (run("chronyc", "tracking") or "chronyc not available").split("\n")[0]),
        ("bladeRF probe (B1)", "USB candidate" if "2cf0:5250" in (usb or "").lower() else "not detected"),
        ("Container engine", next((e for e in ("podman", "docker") if shutil.which(e)), "none")),
    ]


def main() -> None:
    print("| Fact | Value |\n|---|---|")
    for name, value in rows():
        print(f"| {name} | {value.replace('|', '/')} |")
    print("\nRead-only probe; not a benchmark. Record real results in research/HARDWARE-BENCHMARKS.md.")


if __name__ == "__main__":
    main()
