#!/usr/bin/env python3
"""From nothing to a working system: a server on this machine, one edge node on a Pi, then six checks.

    python scripts/pi_quickstart.py --host user@<pi> --dry-run        # print every command, run none
    python scripts/pi_quickstart.py --host user@<pi>                  # about 45 min: build, 30 min of data, checks
    python scripts/pi_quickstart.py --host user@<pi> --sdr sim        # no SoapySDR on the Pi: simulated radio
    python scripts/pi_quickstart.py --host user@<pi> --camera /dev/video0 --camera-model /home/<user>/yolox_nano.onnx

Run it where it can outlive your shell (for example `nohup ... &`); it cleans up after itself when it ends, fails or
gets SIGINT, SIGTERM or SIGHUP (not SIGKILL). To install a Pi for good, see docs/INSTALL.md.

It refuses to start if another run of this script is going, ports 28301 or 28311 are taken, the compose project
sw-int-srv already exists, or an edge process already runs on the Pi. It removes only what it created: that project
(with its volumes), one directory on the Pi (~/overnight/int/<stamp>), one temporary directory here, and it stops
only the edge it started, by pid. The code it copies to ~/signalweave on the Pi stays there; files it overwrites are
kept in ~/signalweave.before-<stamp>. The server image is built as localhost/signalweave:sw-int (and stays), so
signalweave:local is not moved. No sudo, receive-only radio, no password or key is printed.

No camera is opened unless --camera names one. It is then added as node-pi-webcam beside the simulated camera, with no
preview, so no picture is written; only counted events leave the adapter. The simulated camera stays because the
dashboard check needs arrivals, which a real scene may not have. The Pi's Python then needs OpenCV and onnxruntime
(--pi-pythonpath takes more than one directory, separated by colons).

Evidence goes to --out (default research/overnight/<stamp>-w8/). It never edits the benchmark log.
Exit status: 0 all checks passed, 1 a check failed or the run broke, 2 refused to start, 3 passed but some not done.
"""

from __future__ import annotations

import argparse
import fcntl
import glob
import http.cookiejar
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROJECT, NODE, MQTT_PORT, API_PORT = "sw-int-srv", "node-pi", 28301, 28311
BAND = "ism_915"
LOCK_FILE = Path.home() / ".cache/signalweave-pi-quickstart.lock"
IMAGE_OVERRIDE = "scripts/pi_quickstart.compose.yml"
SIM_SENSORS = ("gps", "cam", "wx")
CAMERA_ID = "webcam"  # the real camera's sensor, when --camera is given
PI_PATH = r"/[A-Za-z0-9._/+-]+"  # an absolute path on the Pi, safe in a shell and in TOML
PY_PATHS = (
    "packages/event-schema:packages/plugin-sdk:packages/analytics:apps/edge:adapters/gps:adapters/sdr:"
    "adapters/vision:adapters/environment:simulations"
)
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4"]
CHECKS = {
    "1": "the node reports: /api/nodes has node-pi, fresh, remote_settings true",
    "2": "rf.band_power for ism_915 comes from the real radio (synthetic false, adapter spectrum), at least "
         "25 per 30 minutes, with their flags",
    "3": "events of the simulated adapters carry synthetic true",
    "4": "settings pushes: node-pi-wx off and on from the API; both applied, the sensor shows disabled then ok",
    "5": "tests/dashboard_smoke.py passes against the running API",
    "6": "no loss: every spool row marked sent is in core, backlog 0 at the end",
}


class Refused(Exception):
    """Something is in the way; nothing was created."""


class Failed(Exception):
    """A step broke; the message says which."""


# ---- pure helpers and checks (unit-tested in tests/test_pi_quickstart.py) ------------------------------------------
def result(status: str, detail: str, **extra) -> dict:
    return {"status": status, "detail": detail, **extra}


def min_radio_events(minutes: float) -> int:
    """25 in 30 minutes; a shorter rehearsal is held to the same rate."""
    return max(1, int(minutes * 25 / 30))


def edge_config(sdr: str, camera: str | None = None, model: str | None = None) -> str:
    if sdr == "soapy":
        radio = ('type = "sdr"\nid = "sdr"\nsource = "soapy"\ndriver = "driver=bladerf"\nperiod_s = 60\n'
                 f'bands = [{{ name = "{BAND}", center_hz = 915e6, sample_rate = 2e6 }}]\n')
    else:
        radio = 'type = "sim-sdr"\nid = "sdr"\n'
    # many visits, so that there is an arrival to show from 00:15 UTC on (the default 8 a day start about 06:00)
    others = "".join(f'\n[[adapter]]\ntype = "{t}"\nid = "{i}"\n{extra}'
                     for t, i, extra in (("sim-gps", "gps", ""), ("sim-vision", "cam", "visits_per_day = 1000\n"),
                                         ("sim-weather", "wx", "")))
    if camera:  # no preview_path: no picture is ever written
        others += (f'\n[[adapter]]\ntype = "camera"\nid = "{CAMERA_ID}"\nsource = "{camera}"\n'
                   f'detector = "yolox"\nmodel = "{model}"\n')
    return (f'# written by scripts/pi_quickstart.py\n[node]\nid = "{NODE}"\nclock = "real"\ntick_s = 1.0\n\n'
            f'[privacy]\nprofile = "production"\n\n[[adapter]]\n{radio}{others}')


def check_node_report(http_status: int, nodes: object) -> dict:
    if http_status == 404:
        return result("not done", "the server has no /api/nodes (feature/node-status is not in this tree)")
    if http_status != 200 or not isinstance(nodes, list):
        return result("fail", f"/api/nodes answered {http_status}")
    mine = next((n for n in nodes if n.get("node_id") == NODE), None)
    if mine is None:
        return result("fail", f"/api/nodes does not list {NODE}")
    ok = mine.get("stale") is False and mine.get("remote_settings") is True
    return result("pass" if ok else "fail",
                  f"reported {mine.get('reported')}, stale {mine.get('stale')}, "
                  f"remote_settings {mine.get('remote_settings')}", report=mine)


def epoch(timestamp: str) -> float:
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()


def check_radio(events: list[dict], start: float, minutes: float, sdr: str) -> dict:
    """start: epoch seconds on the Pi's clock. Only events of the measured window count."""
    if sdr != "soapy":
        return result("not done", "run with --sdr sim: no radio was read")
    rows = [e for e in events if e["event_type"] == "rf.band_power" and e["metadata"].get("band") == BAND
            and start <= epoch(e["timestamp"]) <= start + minutes * 60]
    wrong = sum(e["provenance"].get("synthetic") is not False or e["provenance"].get("adapter") != "spectrum"
                for e in rows)
    flags = Counter(f for e in rows for f in e.get("quality", {}).get("flags", []))
    unflagged = len(rows) - flags["uncalibrated"]
    need = min_radio_events(minutes)
    power = [e["metadata"]["power_dbm"] for e in rows]
    ok = len(rows) >= need and not wrong and not unflagged
    return result("pass" if ok else "fail",
                  f"{len(rows)} events (need {need}), {wrong} not from the real radio, "
                  f"{unflagged} without the uncalibrated flag",
                  count=len(rows), required=need, flags=dict(flags),
                  power_dbfs_min=min(power, default=None), power_dbfs_max=max(power, default=None))


def check_synthetic(events: list[dict], sdr: str, camera: bool = False) -> dict:
    sensors = [f"{NODE}-{s}" for s in (*SIM_SENSORS, *(["sdr"] if sdr == "sim" else []))]
    counts, bad = Counter(), Counter()
    for e in events:
        if e["sensor_id"] in sensors:
            counts[e["sensor_id"]] += 1
            bad[e["sensor_id"]] += e["provenance"].get("synthetic") is not True
    missing = [s for s in sensors if not counts[s]]
    wrong = sum(bad.values())
    real = check_camera(events) if camera else None
    return result("fail" if missing or wrong or (real and not real["ok"]) else "pass",
                  f"{sum(counts.values())} events from simulated adapters, {wrong} not marked synthetic"
                  + (f", nothing from {', '.join(missing)}" if missing else "")
                  + (f"; real camera: {real['detail']}" if real else ""),
                  counts=dict(counts), **({"camera": real} if real else {}))


def check_camera(events: list[dict]) -> dict:
    """The real camera is not a simulated adapter: it must have reported, nothing of it marked synthetic, and never
    as degraded or failed. Seeing nobody is normal, so no detection is asked for."""
    mine = [e for e in events if e["sensor_id"] == f"{NODE}-{CAMERA_ID}"]
    synthetic = sum(e["provenance"].get("synthetic") is not False for e in mine)
    faults = sum(e["event_type"] == "sensor.health" and e["metadata"].get("state") in ("degraded", "failed")
                 for e in mine)
    return {"ok": bool(mine) and not synthetic and not faults, "events": len(mine),
            "detail": f"{len(mine)} events, {synthetic} marked synthetic, {faults} degraded or failed reports"}


CAMERA_EXPORT = "camera-events.jsonl"


def camera_export(events: list[dict]) -> list[dict]:
    """What is kept of the real camera's events before the server database goes: the event type, time, track id,
    direction, dwell and quality flags, in time order. Nothing else is copied (no event id, no free text)."""
    keep = []
    for e in events:
        if e.get("sensor_id") != f"{NODE}-{CAMERA_ID}":
            continue
        meta = e.get("metadata") or {}
        row = {"event_type": e.get("event_type"), "ts": e.get("timestamp")}
        row.update({k: meta[k] for k in ("track_id", "direction", "dwell_s") if k in meta})
        row["flags"] = list((e.get("quality") or {}).get("flags") or [])
        keep.append(row)
    return sorted(keep, key=lambda r: str(r["ts"]))


def check_settings(steps: list[dict]) -> dict:
    ok = len(steps) == 2 and all(s["command"] == "applied" and s["state"] == s["want"] for s in steps)
    text = "; ".join(f"{s['want']}: command {s['command']}, sensor {s['state']}" for s in steps)
    return result("pass" if ok else "fail", text or "no command could be sent", steps=steps)


def check_delivery(acked: set[str], produced: set[str], in_core: set[str], backlog: int) -> dict:
    lost = sorted(acked - in_core)
    missing = sorted(produced - in_core)
    ok = bool(produced) and not lost and not missing and backlog == 0
    return result("pass" if ok else "fail",
                  f"{len(produced)} rows in the spool, {len(acked)} marked sent, {len(lost)} of those not in core, "
                  f"{len(missing)} rows not in core at all, backlog {backlog}",
                  produced=len(produced), marked_sent=len(acked), sent_missing=len(lost),
                  missing=len(missing), backlog=backlog, examples=(lost or missing)[:3])


def classify_smoke(returncode: int, output: str) -> dict:
    tail = re.findall(r"^\d+ passed, \d+ failed$", output, re.M)
    fails = [line for line in output.splitlines() if line.startswith("FAIL")]
    if returncode == 0 and tail:
        return result("pass", tail[-1])
    if "Executable doesn't exist" in output:
        return result("not done", "no Chromium that matches this Playwright (set SW_CHROMIUM)")
    return result("fail", "; ".join([*tail[-1:], *fails[:5]]) or f"exit {returncode}: {output.strip()[-300:]}")


def scrub(text: str, hidden: set[str]) -> str:
    for value in sorted(hidden, key=len, reverse=True):
        if value:
            text = text.replace(value, "[hidden]")
    return text


def exit_code(checks: dict, errors: list[str]) -> int:
    states = [c["status"] for c in checks.values()]
    if errors or "fail" in states:
        return 1
    return 3 if "not done" in states else 0


def take_lock():
    """One run at a time: the checks for leftovers cannot see a run that is still building. Held until closed."""
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    f = open(LOCK_FILE, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise Refused(f"another run of this script holds {LOCK_FILE}") from None
    return f


def port_free(addr: str, port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # a connection in TIME_WAIT is not a listener
        try:
            s.bind((addr, port))
        except OSError:
            return False
    return True


# ---- the outside world ---------------------------------------------------------------------------------------------
class Shell:
    """Every command goes through here, so --dry-run prints exactly what a run would execute."""

    def __init__(self, dry: bool = False):
        self.dry = dry

    def run(self, argv: list[str], *, stdin: str | None = None, env: dict | None = None, cwd: Path = ROOT,
            timeout: int = 120, show_stdin: str | None = None) -> subprocess.CompletedProcess:
        if self.dry:
            extra = {k: v for k, v in (env or {}).items() if k.startswith("SW_")}
            prefix = "".join(f"{k}={'<hidden>' if 'PASSWORD' in k else shlex.quote(v)} " for k, v in extra.items())
            print(f"+ {prefix}{shlex.join(argv)}")
            shown = show_stdin if show_stdin is not None else stdin
            if shown:
                print("".join(f"    | {line}\n" for line in shown.splitlines()), end="")
            return subprocess.CompletedProcess(argv, 0, "", "")
        try:
            # never let a child (ssh above all) read this script's own stdin
            return subprocess.run(argv, input=stdin or "", env=env, cwd=cwd, capture_output=True, text=True,
                                  errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(argv, 124, "", f"timed out after {timeout} s")
        except OSError as exc:
            return subprocess.CompletedProcess(argv, 127, "", str(exc))


class Api:
    """The dashboard's own HTTP API, over TLS against the private CA, never through a proxy."""

    def __init__(self, cafile: Path):
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(cafile))),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, object]:
        req = urllib.request.Request(f"https://127.0.0.1:{API_PORT}{path}", method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"x-signalweave": "1", "content-type": "application/json"})
        try:
            with self.opener.open(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as exc:
            return exc.code, None
        except (OSError, ValueError):
            return 0, None


class DryApi:
    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, object]:
        shown = "" if body is None or "password" in body else f" {json.dumps(body)}"
        print(f"+ API {method} https://127.0.0.1:{API_PORT}{path}{shown}")
        return 0, None


# ---- the run -------------------------------------------------------------------------------------------------------
class Run:
    def __init__(self, a: argparse.Namespace, shell: Shell, out: Path, stamp: str):
        self.a, self.sh, self.out, self.stamp, self.dry = a, shell, out, stamp, shell.dry
        self.rd = f"overnight/int/{stamp}"  # relative to the Pi user's home
        self.tmp: Path | None = None
        self.lan = a.lan or ""
        self.api: Api | DryApi = DryApi()
        self.password = ""
        self.hidden: set[str] = set()
        self.compose_started = self.pi_dir_made = self.edge_started = False
        self.virtual = 0.0
        self.checks: dict[str, dict] = {}
        self.errors: list[str] = []
        self.info: dict = {"run_id": stamp, "host": a.host, "minutes": a.minutes, "sdr": a.sdr, "samples": []}
        if a.camera:
            self.info["camera"] = a.camera
        self.acked: set[str] = set()
        self.produced: set[str] = set()
        self.camera_exported = False
        self.found: list[dict] = []  # core's events, as last read
        self.started = 0.0  # Pi epoch at which the edge was started

    # -- plumbing --
    def sleep(self, seconds: float) -> None:
        if self.dry:
            self.virtual += seconds
        else:
            time.sleep(seconds)

    def clock(self) -> float:
        return self.virtual if self.dry else time.monotonic()

    def log(self, msg: str) -> None:
        line = scrub(f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}", self.hidden)
        try:
            print(line, flush=True)
            if not self.dry:
                with open(self.out / "run.log", "a") as f:
                    f.write(line + "\n")
        except OSError:  # a closed terminal must not stop the cleanup
            pass

    def write(self, name: str, text: str) -> None:
        if not self.dry:
            (self.out / name).write_text(scrub(text, self.hidden))

    def local(self, argv: list[str], *, what: str = "", **kw) -> str:
        p = self.sh.run(argv, **kw)
        if p.returncode:
            err = scrub((p.stderr or p.stdout).strip()[-600:], self.hidden)
            raise Failed(f"{what or argv[0]} failed ({p.returncode}): {err}")
        return p.stdout

    def ssh(self, cmd: str, *, stdin: str | None = None, check: bool = True, timeout: int = 120,
            tries: int = 4) -> subprocess.CompletedProcess:
        """Retries only when the connection itself fails, so every command sent here must be safe to repeat."""
        for attempt in range(tries):
            p = self.sh.run(["ssh", *SSH_OPTS, self.a.host, cmd], stdin=stdin, timeout=timeout)
            if p.returncode not in (255, 124):
                break
            if attempt + 1 < tries:
                self.log("the Pi is not answering; retrying in 15 s")
                self.sleep(15)
        if check and p.returncode:
            raise Failed(f"ssh failed ({p.returncode}) for `{cmd[:100]}`: {p.stderr.strip()[-400:]}")
        return p

    def wait(self, what, timeout: float, every: float = 3):
        """Poll until `what()` is truthy; returns its last value."""
        end = self.clock() + timeout
        while True:
            value = what()
            if value or self.dry or self.clock() >= end:
                return value
            self.sleep(every)

    # -- refuse before creating anything --
    def preflight(self) -> None:
        for tool in ("podman", "podman-compose", "openssl", "ssh", "scp", "rsync", "git"):
            if not self.dry and not shutil.which(tool):
                raise Refused(f"{tool} is not installed here")
        p = self.sh.run(["pgrep", "-f", "[p]i_overnight.py"])
        if not self.dry and p.returncode != 1:
            raise Refused("pi_overnight.py is running (or pgrep failed): the Pi is taken")
        self.check_project_absent()
        if not self.lan:
            found = self.local(["hostname", "-I"]).split()
            self.lan = next((x for x in found if x.count(".") == 3 and not x.startswith(("127.", "169.254."))), "")
            if self.dry:
                self.lan = "<LAN-ADDRESS>"
            elif not self.lan:
                raise Refused("no LAN IPv4 address found; give --lan")
        for addr, port in ((self.lan, MQTT_PORT), ("127.0.0.1", API_PORT)):
            if self.dry:
                print(f"# check that {addr}:{port} is free")
            elif not port_free(addr, port):
                raise Refused(f"{addr}:{port} is in use (or not an address of this machine)")
        self.pi_preflight()

    def check_project_absent(self) -> None:
        """A failed query is not an empty answer: it refuses too."""
        queries = (
            (["podman", "ps", "-aq", "--filter", f"label=com.docker.compose.project={PROJECT}"], lambda n: True),
            (["podman", "ps", "-aq", "--filter", f"label=io.podman.compose.project={PROJECT}"], lambda n: True),
            (["podman", "volume", "ls", "--format", "{{.Name}}"], lambda n: n.startswith(f"{PROJECT}_")),
            (["podman", "network", "ls", "--format", "{{.Name}}"], lambda n: n.startswith(f"{PROJECT}_")),
            (["podman", "pod", "ls", "--format", "{{.Name}}"], lambda n: n == f"pod_{PROJECT}"),
        )
        for argv, mine in queries:
            p = self.sh.run(argv)
            if p.returncode:
                raise Refused(f"could not ask podman whether {PROJECT} exists: {p.stderr.strip()[-200:]}")
            found = [n for n in p.stdout.split() if mine(n)]
            if found:
                raise Refused(f"compose project {PROJECT} already exists ({found[0]}); remove it yourself first")

    def pi_python(self, code: str) -> str:
        path = f"PYTHONPATH={shlex.quote(self.a.pi_pythonpath)} " if self.a.pi_pythonpath else ""
        return f"{path}~/sw-venv/bin/python -c {shlex.quote(code)}"

    def pi_preflight(self) -> None:
        try:
            running = self.ssh("pgrep -af '[s]ignalweave_edge.main|[r]xbench'; test $? -le 1", tries=2).stdout.strip()
        except Failed as exc:
            raise Refused(f"cannot ask the Pi what is running: {exc}") from None
        if running:
            raise Refused(f"an edge or radio process is already running on the Pi: {running.splitlines()[0][:200]}")
        if self.ssh(self.pi_python("import paho.mqtt.client, jsonschema"), check=False).returncode:
            raise Refused("~/sw-venv on the Pi is missing, or lacks paho-mqtt or jsonschema")
        if self.a.sdr == "soapy":
            # a driver may log the radio's serial number while it looks, below this level
            code = ("import numpy, SoapySDR; SoapySDR.setLogLevel(SoapySDR.SOAPY_SDR_WARNING); "
                    "print(len(SoapySDR.Device.enumerate('driver=bladerf')))")
            p = self.ssh(self.pi_python(code), check=False)
            found = (p.stdout.strip().splitlines() or ["0"])[-1]
            if not self.dry and (p.returncode or not found.isdigit() or int(found) < 1):
                why = p.stderr.strip().splitlines()[-1:] if p.returncode else ["no bladeRF found"]
                raise Refused(f"the radio cannot be used through SoapySDR on the Pi ({' '.join(why)}). Make "
                              "`import SoapySDR` work (package python3-soapysdr, or --pi-pythonpath DIR), or run with "
                              "--sdr sim, which records check 2 as not done")
        if self.a.camera:
            device, model = shlex.quote(self.a.camera), shlex.quote(self.a.camera_model)
            if self.ssh(f"test -c {device} && test -r {device}", check=False).returncode:
                raise Refused(f"{self.a.camera} on the Pi is not a camera device this user can read")
            if self.ssh(f"test -f {model} && test -r {model}", check=False).returncode:
                raise Refused(f"no readable detector model at {self.a.camera_model} on the Pi")
            if self.ssh(self.pi_python("import cv2, onnxruntime"), check=False).returncode:
                raise Refused("the Pi's Python cannot import cv2 and onnxruntime, which --camera needs (give the "
                              "directory holding them in --pi-pythonpath)")
        self.info["throttled_before"] = self.ssh("vcgencmd get_throttled").stdout.strip()

    # -- server here --
    def compose_env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith("SW_")}  # nothing inherited changes the stack
        env.update(SW_SECRETS=str(self.tmp / "secrets"), SW_MQTT_BIND=self.lan, SW_MQTT_PORT=str(MQTT_PORT),
                   SW_API_BIND="127.0.0.1", SW_API_PORT=str(API_PORT))
        return env

    def compose(self, *args: str, timeout: int = 300) -> subprocess.CompletedProcess:
        files = ["-f", "compose.secure.yml", *([] if self.a.no_build else ["-f", IMAGE_OVERRIDE])]
        return self.sh.run(["podman-compose", "-p", PROJECT, *files, "--profile", "server", *args],
                           env=self.compose_env(), timeout=timeout)

    def cid(self, service: str) -> str:
        out = self.local(["podman", "ps", "-aq", "--filter", f"label=com.docker.compose.project={PROJECT}",
                          "--filter", f"label=com.docker.compose.service={service}"]).split()
        if self.dry:
            return f"<{service}-container>"
        if len(out) != 1:
            raise Failed(f"expected one {service} container, found {len(out)}")
        return out[0]

    def server_up(self) -> None:
        if self.dry:
            self.tmp = Path("<TMP>/sw-int-XXXXXXXX")
            print(f"# mktemp -d {self.tmp} (mode 700)")
        else:
            self.tmp = Path(tempfile.mkdtemp(prefix="sw-int-"))
        sec = self.tmp / "secrets"
        self.local([sys.executable, str(ROOT / "scripts/init_secrets.py"), str(sec), "--node", NODE,
                    "--host", self.lan], what="init_secrets.py")
        if not self.dry:
            for f in (*sec.glob("*.password"), *sec.glob("commands/*.key"), sec / "metrics-token"):
                self.hidden.add(f.read_text().strip())
        self.check_project_absent()  # again, right before the first command that `down -v` would undo
        self.compose_started = True
        self.log(f"starting {PROJECT}" + ("" if self.a.no_build else " (building localhost/signalweave:sw-int)"))
        p = self.compose("up", "-d", "--no-build" if self.a.no_build else "--build", timeout=1800)
        if p.returncode:
            raise Failed(f"server profile did not start: {p.stderr.strip()[-600:]}")
        self.api = DryApi() if self.dry else Api(sec / "ca.crt")
        if not self.wait(lambda: self.api.call("GET", "/api/health")[0] == 200, 180) and not self.dry:
            raise Failed("the API did not answer within 180 s")
        self.password = secrets.token_urlsafe(24)
        self.hidden.add(self.password)
        self.local(["podman", "exec", "-i", self.cid("api"), "python", "-m", "signalweave_api.users", "add", "admin",
                    "--role", "admin"], stdin=self.password + "\n", show_stdin="<random password, not shown>",
                   what="creating the admin account")
        self.login()

    def login(self) -> None:
        status, _ = self.api.call("POST", "/api/login", {"username": "admin", "password": self.password})
        if status != 200 and not self.dry:
            raise Failed(f"login answered {status}")

    # -- edge on the Pi --
    def deploy(self) -> None:
        files = self.local(["git", "ls-files", "-z"])  # tracked files only: no secrets, databases or raw data
        files = "\0".join(f for f in files.split("\0") if f and not f.startswith("research/"))
        # whatever is overwritten in ~/signalweave is kept next to it
        self.local(["rsync", "-a", "--backup", f"--backup-dir=../signalweave.before-{self.stamp}",
                    "--from0", "--files-from=-", "-e", shlex.join(["ssh", *SSH_OPTS]), "./",
                    f"{self.a.host}:signalweave/"], stdin=files, timeout=600,
                   show_stdin="<tracked files from git ls-files, without research/>")
        self.pi_dir_made = True
        self.ssh(f"umask 077 && mkdir -p {self.rd}/secrets")
        sec = self.tmp / "secrets"
        for name in ("ca.crt", f"{NODE}.password", f"commands/{NODE}.key"):
            self.local(["scp", "-q", *SSH_OPTS, str(sec / name),
                        f"{self.a.host}:{self.rd}/secrets/{Path(name).name}"], what=f"copying {name}")
        self.ssh(f"chmod 600 {self.rd}/secrets/*")
        self.ssh(f"cat > {self.rd}/edge.toml", stdin=edge_config(self.a.sdr, self.a.camera, self.a.camera_model))

    def run_script(self) -> str:
        d = f"$HOME/{self.rd}"
        paths = PY_PATHS + (f":{self.a.pi_pythonpath}" if self.a.pi_pythonpath else "")
        env = {
            "PYTHONPATH": shlex.quote(paths), "SW_NODE_ID": NODE, "SW_MQTT_HOST": shlex.quote(self.lan),
            "SW_MQTT_PORT": str(MQTT_PORT), "SW_MQTT_USER": NODE, "SW_MQTT_CAFILE": f"{d}/secrets/ca.crt",
            "SW_MQTT_PASSWORD_FILE": f"{d}/secrets/{NODE}.password",
            "SW_COMMAND_KEY_FILE": f"{d}/secrets/{NODE}.key", "SW_REMOTE_STATE": f"{d}/remote.json",
            "SW_SPOOL_PATH": f"{d}/spool.db",
        }
        exports = "".join(f"export {k}={v}\n" for k, v in env.items())
        return (f'cd "$HOME/signalweave" || exit 1\n{exports}echo $$ > "{d}/edge.pid"\n'
                f'exec "$HOME/sw-venv/bin/python" -m signalweave_edge.main "{d}/edge.toml" >> "{d}/edge.log" 2>&1\n')

    def mine(self) -> str:
        """Shell: sets p to the pid this run started, and mine() says whether that pid is still that edge."""
        return (f"p=$(cat {self.rd}/edge.pid 2>/dev/null); "
                f"mine() {{ [ -n \"$p\" ] && cat /proc/$p/cmdline 2>/dev/null | tr '\\0' ' ' "
                f"| grep -qF '{self.rd}/edge.toml'; }}; ")

    def start_edge(self) -> None:
        self.ssh(f"cat > {self.rd}/run.sh", stdin=self.run_script())
        self.edge_started = True
        self.ssh(f"test -e {self.rd}/edge.pid || (setsid nohup bash {self.rd}/run.sh > /dev/null 2>&1 "
                 "< /dev/null &); sleep 5")
        if not self.edge_alive():
            raise Failed("the edge did not start; see edge.log")

    def edge_alive(self) -> bool:
        p = self.ssh(self.mine() + "mine && echo yes || echo no")
        return self.dry or p.stdout.strip() == "yes"

    def stop_edge(self) -> None:
        self.ssh(self.mine() + "mine || exit 0; kill $p; for i in $(seq 20); do mine || exit 0; sleep 1; done; "
                 "kill -9 $p; sleep 1; ! mine")

    # -- observations --
    def spool(self) -> dict | None:
        code = ("import json,os,sqlite3\n"
                f"c=sqlite3.connect('file:'+os.path.expanduser('~/{self.rd}/spool.db')+'?mode=ro',uri=True,timeout=10)\n"
                "r=c.execute('select event_id,sent from spool').fetchall()\n"
                "print(json.dumps({'all':[x[0] for x in r],'sent':[x[0] for x in r if x[1]==1]}))")
        p = self.ssh(f"python3 -c {shlex.quote(code)}", check=False)
        try:
            s = json.loads(p.stdout)
        except ValueError:
            return None
        self.produced |= set(s["all"])
        self.acked |= set(s["sent"])
        return {"rows": len(s["all"]), "backlog": len(s["all"]) - len(s["sent"])}

    def core_events(self) -> list[dict]:
        code = ("import sqlite3\nfor (b,) in sqlite3.connect('/data/core.db').execute("
                f"\"select body from events where node_id='{NODE}'\"): print(b)")
        out = self.local(["podman", "exec", self.cid("core"), "python", "-c", code], what="reading core's events")
        return [json.loads(line) for line in out.splitlines() if line.startswith("{")]

    def sample(self) -> None:
        s: dict = {"alive": self.edge_alive()}
        s.update(self.spool() or {"backlog": None})
        p = self.ssh(self.mine() + "mine && ps -o rss=,cputimes=,etimes= -p $p; vcgencmd get_throttled; "
                     "vcgencmd measure_temp", check=False)
        for line in p.stdout.splitlines():
            parts = line.split()
            if len(parts) == 3 and all(x.isdigit() for x in parts):
                rss, cpu, elapsed = map(int, parts)
                s.update(rss_mib=round(rss / 1024, 1), cpu_percent_of_one_core=round(100 * cpu / max(elapsed, 1), 2))
            elif line.startswith(("throttled=", "temp=")):
                key, _, value = line.partition("=")
                s[key] = value
        self.info["samples"].append(s)
        self.log(f"sample: {json.dumps(s)}")

    def measure(self) -> None:
        now = self.ssh("date +%s").stdout.strip()
        self.started = self.info["edge_started_pi_epoch"] = 0 if self.dry else int(now)
        self.start_edge()
        end = self.clock() + self.a.minutes * 60
        self.log(f"edge running; measuring for {self.a.minutes:g} minutes")
        while self.clock() < end:
            self.sleep(min(self.a.check_every, max(1, end - self.clock())))
            if self.dry:
                print(f"# the next commands repeat every {self.a.check_every:g} s until the time is up")
                end = self.clock()
            try:
                self.sample()
            except Failed as exc:  # the Pi may drop off the network for a while; the edge keeps spooling
                self.log(f"sample not taken: {exc}")
                continue
            if not self.info["samples"][-1]["alive"]:
                self.errors.append("the edge process ended during the measurement")
                break

    # -- checks --
    def check(self, key: str, fn) -> None:
        if self.dry:
            print(f"# check {key}: {CHECKS[key]}")
        try:
            res = fn()
        except Exception as exc:  # noqa: BLE001 - one check breaking must not lose the others
            res = result("fail", scrub(f"the check itself broke: {type(exc).__name__}: {exc}", self.hidden))
        if not self.dry:
            self.checks[key] = {"title": CHECKS[key], **res}
            self.log(f"check {key}: {res['status']} ({res['detail']})")
            self.save()

    def node_report(self) -> dict:
        def fetch() -> dict | None:
            got = check_node_report(*self.api.call("GET", "/api/nodes"))
            self.last = got
            return got if got["status"] != "fail" else None

        self.wait(fetch, 90, 10)
        return self.last

    def settings(self) -> dict:
        sensor, steps = f"{NODE}-wx", []

        def command_state(seq) -> str | None:
            rows = self.api.call("GET", "/api/commands")[1]
            state = next((c["state"] for c in rows or [] if c["seq"] == seq and c["node_id"] == NODE), None)
            return state if state != "pending" else None

        def sensor_state() -> str | None:
            rows = self.api.call("GET", "/api/adapters")[1]
            return next((x["state"] for x in rows or [] if x["sensor_id"] == sensor), None)

        for enabled, want in ((False, "disabled"), (True, "ok")):  # "on" is sent even if "off" failed
            status, body = self.api.call("POST", f"/api/nodes/{NODE}/settings",
                                         {"adapters": {sensor: {"enabled": enabled}}})
            if status != 200:
                steps.append({"want": want, "command": f"refused ({status})", "state": None})
                continue
            command = self.wait(lambda s=body["seq"]: command_state(s), 120) or "pending"
            self.wait(lambda w=want: sensor_state() == w, 60)
            steps.append({"want": want, "command": command, "state": sensor_state()})
        return check_settings(steps)

    def dashboard(self) -> dict:
        smoke = ROOT / "tests/dashboard_smoke.py"
        if not self.dry and "SW_IGNORE_TLS" not in smoke.read_text():
            return result("not done", "tests/dashboard_smoke.py in this tree cannot accept the private CA")
        uv = ["uv", "run", "--offline", "--no-project", "--with", "playwright", "python"]  # leaves .venv alone
        probe = self.sh.run([*uv, "-c", "import playwright"], timeout=300)
        if probe.returncode:
            return result("not done", f"Playwright cannot be resolved offline: {probe.stderr.strip()[-300:]}")
        env = {k: v for k, v in os.environ.items() if k not in ("SW_WRITE_TESTS", "SW_REPORT", "SW_EXPECT_ARRIVALS")}
        env.update(SW_URL=f"https://127.0.0.1:{API_PORT}", SW_USER="admin", SW_PASSWORD=self.password,
                   SW_IGNORE_TLS="1")
        p = self.sh.run([*uv, str(smoke)], env=env, timeout=600)
        if "Executable doesn't exist" in p.stdout + p.stderr and not env.get("SW_CHROMIUM"):
            builds = sorted(glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome")),
                            key=lambda s: int((re.search(r"chromium-(\d+)", s) or [0, 0])[1]))
            if builds:
                env["SW_CHROMIUM"] = builds[-1]
                p = self.sh.run([*uv, str(smoke)], env=env, timeout=600)
        output = p.stdout + p.stderr
        self.write("dashboard_smoke.txt", output)
        verdict = classify_smoke(p.returncode, scrub(output, self.hidden))
        if self.a.camera:
            verdict["detail"] += " (arrivals and zones may be the simulated camera's)"
        return verdict

    def delivery(self) -> dict:
        drained = {"backlog": -1}

        def empty() -> bool:
            s = self.spool()
            if s:
                drained.update(s)
            return bool(s) and s["backlog"] == 0

        self.wait(empty, 150, 2)
        rows = set(self.produced)  # core is read after this, so every row seen so far has had time to arrive
        in_core = {e["event_id"] for e in self.core_events()}
        return check_delivery(self.acked, rows, in_core, drained["backlog"])

    def verify(self) -> None:
        try:
            self.login()  # a session lasts 12 h, a long measurement can outlive it
        except Failed as exc:  # the checks that need it will say so; the others can still be made
            self.errors.append(str(exc))
            self.log(self.errors[-1])
        self.check("1", self.node_report)
        self.check("4", self.settings)
        self.check("5", self.dashboard)
        self.check("6", self.delivery)
        try:
            self.sample()
        except Failed as exc:
            self.log(f"last sample not taken: {exc}")
        self.info["throttled_after"] = self.ssh("vcgencmd get_throttled", check=False).stdout.strip() or "not read"

        def events() -> list[dict]:
            found = self.core_events()
            self.found = found
            self.info["events_in_core_by_type"] = dict(Counter(e["event_type"] for e in found))
            return found

        self.check("2", lambda: check_radio(events(), self.started, self.a.minutes, self.a.sdr))
        self.check("3", lambda: check_synthetic(events(), self.a.sdr, bool(self.a.camera)))
        if self.a.camera:
            self.export_camera()

    def export_camera(self) -> None:
        """Before cleanup removes the server's database: keep the real camera's events, one JSON object a line.
        cleanup() calls it too, so a run that stops early keeps what was recorded."""
        if self.camera_exported:
            return
        try:
            found = self.found or self.core_events()
            rows = camera_export(found)
            self.write(CAMERA_EXPORT, "".join(json.dumps(r) + "\n" for r in rows))
            self.camera_exported = True
            self.info["camera_events_exported"] = len(rows)
            self.log(f"exported {len(rows)} events of the real camera to {CAMERA_EXPORT}")
        except Exception as exc:  # noqa: BLE001 - the export must not stop the cleanup
            self.errors.append(scrub(f"camera export: {exc}", self.hidden))
            self.log(self.errors[-1])

    # -- leaving --
    def collect_logs(self) -> None:
        if self.edge_started:
            self.write("edge.log", self.ssh(f"cat {self.rd}/edge.log", check=False, tries=2).stdout)
        if self.compose_started:
            for service in ("mqtt", "core", "api"):
                try:
                    p = self.sh.run(["podman", "logs", "--tail", "2000", self.cid(service)])
                except Failed:
                    continue
                self.write(f"server-{service}.log", p.stdout + p.stderr)

    def cleanup(self) -> None:
        """Only what this run created. Every step is tried, whatever happened to the one before."""

        def step(what: str, fn) -> None:
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                self.errors.append(scrub(f"cleanup: {what}: {exc}", self.hidden))
                self.log(self.errors[-1])

        stopped = True

        def down() -> None:
            p = self.compose("down", "-v")
            if p.returncode:
                raise Failed(f"`down -v` of {PROJECT} failed: {p.stderr.strip()[-300:]}")
            try:
                self.check_project_absent()
            except Refused as exc:
                raise Failed(f"left behind after `down -v`: {exc}") from None

        def stop() -> None:
            nonlocal stopped
            stopped = False
            self.stop_edge()
            stopped = True

        def remove_pi_dir() -> None:
            # if the edge could not be stopped, keep its pid file for whoever stops it; the secrets still go
            self.ssh(f"rm -rf {self.rd}" if stopped else f"rm -rf {self.rd}/secrets")

        if self.a.camera and self.compose_started and not self.dry:
            step("exporting the camera events", self.export_camera)
        if self.edge_started:
            step(f"stopping the edge (pid in ~/{self.rd}/edge.pid on the Pi)", stop)
        step("saving logs", self.collect_logs)
        if self.pi_dir_made:
            step(f"removing ~/{self.rd} on the Pi (it holds this run's password and key)", remove_pi_dir)
        if self.compose_started:
            step(f"removing compose project {PROJECT}", down)
        if self.tmp and not self.dry:
            step(f"removing {self.tmp}", lambda: shutil.rmtree(self.tmp))

    def save(self) -> None:
        if self.dry:
            return
        doc = {**self.info, "checks": dict(sorted(self.checks.items())), "errors": self.errors}
        self.write("results.json", json.dumps(doc, indent=2, default=str))
        radio = "bladeRF via SoapySDR" if self.a.sdr == "soapy" else "SIMULATED"
        if self.a.camera:
            radio += f"; real camera {self.a.camera} beside the simulated one"
        lines = [f"# Pi quick start run {self.stamp}", "",
                 f"{self.a.minutes:g} minutes, radio: {radio}, commit {self.info.get('commit', 'unknown')}", "",
                 "| Check | Result | Detail |", "|---|---|---|"]
        for key, title in CHECKS.items():
            c = self.checks.get(key, {"status": "not done", "detail": "not reached"})
            lines.append(f"| {key}. {title} | {c['status']} | {c['detail']} |".replace("\n", " "))
        rss = [s["rss_mib"] for s in self.info["samples"] if "rss_mib" in s]
        cpu = [s["cpu_percent_of_one_core"] for s in self.info["samples"] if "cpu_percent_of_one_core" in s]
        lines += ["", f"Edge RSS max {max(rss, default='not measured')} MiB; CPU since start "
                  f"{cpu[-1] if cpu else 'not measured'} % of one core.",
                  f"get_throttled before {self.info.get('throttled_before', 'not read')}, after "
                  f"{self.info.get('throttled_after', 'not read')}.", ""]
        lines += [f"- ERROR: {e}" for e in self.errors]
        self.write("SUMMARY.md", "\n".join(lines) + "\n")

    def main(self) -> int:
        refused = lock = None
        try:
            if not self.dry:
                lock = take_lock()
            try:
                self.preflight()
            except Failed as exc:  # nothing exists yet, so a command that fails here is a refusal
                raise Refused(str(exc)) from None
            self.info["commit"] = self.local(["git", "describe", "--always", "--dirty"]).strip()
            self.server_up()
            self.deploy()
            self.measure()
            self.verify()
        except Refused as exc:
            refused = str(exc)
            self.errors.append(f"refused to start: {exc}")
            self.log(self.errors[-1])
        except KeyboardInterrupt:
            self.errors.append("interrupted")
            self.log("interrupted; cleaning up")
        except Exception as exc:  # noqa: BLE001 - whatever broke, clean up and record it
            self.errors.append(scrub(f"{type(exc).__name__}: {exc}", self.hidden))
            self.log(self.errors[-1])
        finally:
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(sig, signal.SIG_IGN)  # a second Ctrl-C must not leave things behind
            self.cleanup()
            for key, title in CHECKS.items():
                if not self.dry:
                    self.checks.setdefault(key, {"title": title, **result("not done", "the run did not get there")})
            self.save()
            if lock:
                lock.close()
        if self.dry:
            return 2 if refused else 0
        self.log(f"evidence in {self.out}")
        return 2 if refused else exit_code(self.checks, self.errors)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", required=True, help="ssh target of the Pi, user@address (key login, no password)")
    ap.add_argument("--minutes", type=float, default=30, help="how long to collect data (default 30)")
    ap.add_argument("--sdr", choices=("soapy", "sim"), default="soapy", help="sim: no radio; check 2 is not done")
    ap.add_argument("--out", type=Path, help="evidence directory (default research/overnight/<stamp>-w8/)")
    ap.add_argument("--lan", help="this machine's address as the Pi reaches it (default: first of `hostname -I`)")
    ap.add_argument("--pi-pythonpath", help="absolute directory on the Pi with packages ~/sw-venv lacks (SoapySDR's "
                    "binding, or OpenCV and onnxruntime for --camera); several are separated by colons")
    ap.add_argument("--camera", metavar="DEVICE", help="also run this real webcam on the Pi, e.g. /dev/video0 "
                    "(default: no camera is opened)")
    ap.add_argument("--camera-model", metavar="PATH", help="absolute path on the Pi of the detector's ONNX model")
    ap.add_argument("--no-build", action="store_true", help="use the existing signalweave:local image as it is")
    ap.add_argument("--check-every", type=float, default=300, help="seconds between samples (default 300)")
    ap.add_argument("--dry-run", action="store_true", help="print every command without running any")
    a = ap.parse_args(argv)
    if a.host.startswith("-"):
        ap.error("--host must be user@address")
    if not (0 < a.minutes <= 24 * 60 and a.check_every >= 1):
        ap.error("--minutes must be above 0 and at most 1440, --check-every at least 1")
    if a.pi_pythonpath and not re.fullmatch(rf"{PI_PATH}(:{PI_PATH})*", a.pi_pythonpath):
        ap.error("--pi-pythonpath must be absolute paths without spaces, separated by colons")
    if bool(a.camera) != bool(a.camera_model):
        ap.error("--camera and --camera-model go together")
    if a.camera and not (re.fullmatch(PI_PATH, a.camera) and a.camera.startswith("/dev/")):
        ap.error("--camera must be a device under /dev/")
    if a.camera_model and not re.fullmatch(PI_PATH, a.camera_model):
        ap.error("--camera-model must be an absolute path without spaces")
    if a.lan:
        try:
            ip = ipaddress.IPv4Address(a.lan)
        except ValueError:
            ap.error("--lan must be an IPv4 address")
        if ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_reserved:
            ap.error("--lan must be the address of one network interface the Pi can reach")
    return a


def main(argv: list[str] | None = None) -> int:
    a = parse_args(argv)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = (a.out or ROOT / "research/overnight" / f"{stamp}-w8").resolve()
    if not a.dry_run:
        out.mkdir(parents=True, exist_ok=True)

    def interrupt(*_):
        raise KeyboardInterrupt

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) != signal.SIG_IGN:  # under nohup a hangup must stay ignored
            signal.signal(sig, interrupt)
    return Run(a, Shell(dry=a.dry_run), out, stamp).main()


if __name__ == "__main__":
    sys.exit(main())
