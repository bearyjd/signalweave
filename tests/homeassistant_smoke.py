#!/usr/bin/env python3
"""Alerts, MQTT states and an API token against a real Home Assistant, in a container that has no way out.

    python tests/homeassistant_smoke.py [--no-wait]

Not collected by pytest. It needs podman, slirp4netns, openssl, `ip`, `unshare` and a Python with the project's packages
(paho-mqtt, fastapi, uvicorn). It downloads two images (Home Assistant, 2.6 GB on disk, and the broker), both pinned by
digest, into a podman store of its own below TMPDIR; SW_IMAGE_STORE names a store that has them already (it is only
read). The machine's own podman is not used. About 11 minutes, and 17 more for what takes its time (a problem ends 10
minutes after its cause, the states 10 minutes after core); `--no-wait` leaves that out and says so. Not across
midnight UTC. SW_KEEP_LOGS=<folder>: the logs are copied there.

What runs where:
  containers       Home Assistant and the broker (image, configuration and options of compose.secure.yml), in a network
                   without a route to anywhere. Home Assistant's names are asked of a resolver here, which knows
                   none and writes each down.
  this tree        core, and a second API for the token, in that network's namespace, straight from the source; the API
                   that this script talks to ("the dashboard") on 127.0.0.1, so that it can be closed.
  the phone        none. A stand-in is registered as the companion app registers a phone, with an address here in place
                   of Google's or Apple's service, so that what Home Assistant would send there can be read.

The automation and the REST sensor are taken from docs/ALERTS.md and docs/DEPLOYMENT.md as they are written there, so a
change of the guide is tried too; the MQTT settings are typed in here. All data is made up. The events of node `yard`
are marked as real, because the states for Home Assistant count nothing else. Ports of this machine: 127.0.0.1:28511 to
28513.
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import shutil
import signal
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HA_IMAGE = ("ghcr.io/home-assistant/home-assistant:2026.12.3"
            "@sha256:fa89e5dd48140095bf5294949a4c8fdf5fd1bcf25bd2ef5b94638a68a140bbae")
NET, HERE, HA_IP, BROKER_IP, BRIDGE = "10.89.77.0/24", "10.89.77.1", "10.89.77.10", "10.89.77.2", "swha0"
HA_PORT, API_PORT, MQTT_PORT = 28511, 28512, 28513  # on 127.0.0.1
PUSH_PORT, TOKEN_API_PORT = 28514, 8443  # on HERE, which only that network has
WEBHOOK = "a-long-random-id"  # as in docs/ALERTS.md
PASSWORD = "correct horse battery"
SHOWN_AFTER = 75  # core publishes every 60 s
PATHS = re.findall(r'"([^"]+)"', re.search(r"pythonpath = \[(.*?)\]", (ROOT / "pyproject.toml").read_text(), re.S)[1])


# -- inside the network: a resolver that knows no name, and the "push service" ---------------------------------------
def inside(folder: Path) -> None:
    import socket

    def resolver() -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind((HERE, 53))
        with (folder / "names").open("a", buffering=1) as log:
            while True:
                data, who = s.recvfrom(65535)
                at, words = 12, []
                while at < len(data) and (size := data[at]):
                    words.append(data[at + 1:at + 1 + size].decode("ascii", "replace"))
                    at += 1 + size
                log.write(f"{who[0]} {'.'.join(words)}\n")
                s.sendto(data[:2] + bytes([0x81, 0x83, 0, 1]) + bytes(6) + data[12:at + 5], who)

    class Push(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with (folder / "pushed").open("a") as log:
                log.write(json.dumps({"at": time.time(), "title": body.get("title"),
                                      "message": body["message"]}) + "\n")
            answer = b"{}"
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *_a):
            pass
    threading.Thread(target=resolver, daemon=True).start()
    server = ThreadingHTTPServer((HERE, PUSH_PORT), Push)
    (folder / "inside-ready").touch()
    server.serve_forever()


# -- the run ---------------------------------------------------------------------------------------------------------
class Failed(Exception):
    pass


def tell(text: str) -> None:
    try:
        print(text, flush=True)
    except OSError:  # nobody reads it any more: that must not keep the run from being cleaned up
        pass


class Checks:
    def __init__(self):
        self.good, self.bad, self.not_run, self.began = 0, [], [], time.monotonic()

    def skip(self, text: str, why: str) -> None:
        self.not_run.append(text)
        tell(f"NOT RUN: {text} [{why}]")

    def step(self, text: str) -> None:
        tell(f"\n== {text} ({time.monotonic() - self.began:.0f} s)")

    def __call__(self, good, text: str, seen="") -> bool:
        if good:
            self.good += 1
        else:
            self.bad.append(text)
        tell(f"{'ok' if good else 'FAIL'}: {text}" + (f" [{seen}]" if seen != "" else ""))
        return bool(good)


def until(look, seconds: float, every: float = 0.5):
    """What `look` gives once it is true, else the last thing it gave."""
    end = time.monotonic() + seconds
    while True:
        got = look()
        if got or time.monotonic() >= end:
            return got
        time.sleep(every)


def request(url, body=None, *, method=None, headers=None, opener=None, timeout=10.0):
    """(status, JSON or text). `body`: a dict goes as JSON, bytes as they are."""
    headers = dict(headers or {})
    if isinstance(body, (dict, list)):
        body, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    req = urllib.request.Request(url, body, headers, method=method)
    try:
        with (opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))).open(req, timeout=timeout) as r:
            status, text = r.status, r.read().decode()
    except urllib.error.HTTPError as exc:
        status, text = exc.code, exc.read().decode()
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


class Trial:
    def __init__(self, folder: Path, check: Checks):
        self.w, self.check, self.procs = folder, check, {}
        self.home, self.logs, self.secrets, self.ha = (folder / n for n in ("home", "log", "secrets", "ha"))
        for d in (self.home / ".config/containers", self.logs, self.ha, folder / "tmp", folder / "db"):
            d.mkdir(parents=True)
        (folder / "run").mkdir(mode=0o700)
        self.env = {"PATH": os.environ["PATH"] + ":/usr/sbin:/sbin", "USER": os.environ.get("USER", "user"),
                    "LANG": "C.UTF-8", "HOME": str(self.home), "XDG_RUNTIME_DIR": str(folder / "run"),
                    "TMPDIR": str(folder / "tmp"), "DISABLE_HC_SYSTEMD": "true", "PYTHONDONTWRITEBYTECODE": "1"}
        conf = self.home / ".config/containers"
        # locks in a file, not among those of the machine's podman; slirp4netns, because AppArmor may keep pasta out
        (conf / "containers.conf").write_text(
            '[engine]\ncgroup_manager = "cgroupfs"\nevents_logger = "file"\nlock_type = "file"\n'
            '[containers]\nlog_driver = "k8s-file"\n[network]\ndefault_rootless_network_cmd = "slirp4netns"\n')
        if store := os.environ.get("SW_IMAGE_STORE"):
            (conf / "storage.conf").write_text(f'[storage]\ndriver = "overlay"\n[storage.options]\n'
                                               f'additionalimagestores = ["{store}"]\n')
        self.token = self.refresh = ""
        self.nodes, self.beats, self.over, self.read = {}, {}, threading.Event(), 0
        self.db = folder / "db/core.db"

    # programs
    def run(self, *cmd, wanted=0, **kw) -> str:
        r = subprocess.run([str(c) for c in cmd], env=self.env, capture_output=True, text=True, **kw)
        if wanted is not None and r.returncode != wanted:
            raise Failed(f"{' '.join(str(c) for c in cmd[:4])} ... ended with {r.returncode}: {r.stderr[-1500:]}")
        return r.stdout

    def podman(self, *args, **kw) -> str:
        return self.run("podman", *args, **kw)

    def start(self, name: str, cmd: list, env: dict | None = None, *, netns: bool) -> None:
        """A program of this tree. `netns`: in the network of the containers, with the resolver of this script."""
        pid = self.w / f"{name}.pid"
        pid.unlink(missing_ok=True)
        cmd = ["bash", "-c", (f'mount --bind "{self.w}/resolv.conf" /etc/resolv.conf && ' if netns else "")
               + f'echo $$ > "{pid}" && exec "$@"', name, *map(str, cmd)]
        if netns:
            cmd = ["podman", "unshare", "--rootless-netns", "unshare", "-m", *cmd]
        with (self.logs / name).open("a") as log:
            proc = subprocess.Popen(cmd, cwd=ROOT, stdout=log, stderr=log, env={
                **self.env, "PYTHONPATH": ":".join(str(ROOT / p) for p in PATHS), **(env or {})})
        if not until(lambda: pid.exists() and pid.read_text().strip(), 20, 0.1):
            raise Failed(f"{name} did not start: {(self.logs / name).read_text()[-1500:]}")
        self.procs[name] = proc, int(pid.read_text())

    def stop(self, name: str) -> None:
        proc, pid = self.procs.pop(name)
        if proc.poll() is None:  # still ours: the number is not used again before its parent has ended
            os.kill(pid, signal.SIGTERM)
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            os.kill(pid, signal.SIGKILL)
            proc.wait(15)

    # SignalWeave
    def core(self) -> None:
        self.start("core", [sys.executable, "-m", "signalweave_core.mqtt_ingest"], {
            "SW_MQTT_HOST": BROKER_IP, "SW_MQTT_PORT": "8883", "SW_MQTT_CAFILE": str(self.secrets / "ca.crt"),
            "SW_MQTT_USER": "core", "SW_MQTT_PASSWORD_FILE": str(self.secrets / "core.password"),
            "SW_DB_PATH": str(self.db), "SW_HOMEASSISTANT": "1",
            "SW_OWN_PORTS": f"127.0.0.1:{MQTT_PORT},127.0.0.1:{API_PORT}"}, netns=True)

    def api(self, name: str, host: str, port: int, *, netns: bool) -> None:
        self.start(name, [sys.executable, "-m", "signalweave_api.main"], {
            "SW_DB_PATH": str(self.db), "SW_AUTH_DB": str(self.w / "db/auth.db"), "SW_API_HOST": host,
            "SW_API_PORT": str(port), "SW_TLS_CERT": str(self.secrets / "api.crt"),
            "SW_TLS_KEY": str(self.secrets / "api.key"), "SW_ALLOWED_HOSTS": f"localhost,127.0.0.1,{HERE}"},
            netns=netns)

    def dashboard(self) -> None:
        """Opens it and signs in."""
        self.api("dashboard", "127.0.0.1", API_PORT, netns=False)
        tls = ssl.create_default_context(cafile=str(self.secrets / "ca.crt"))
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=tls),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

        def there():
            try:
                return self.ask("/api/health")
            except OSError:
                return None
        if not until(there, 30):
            raise Failed("the API does not answer")
        self.ask("/api/login", {"username": "admin", "password": PASSWORD})

    def ask(self, path: str, body=None, method=None):
        status, got = request(f"https://localhost:{API_PORT}{path}", body, method=method, opener=self.opener,
                              headers={"X-SignalWeave": "1"})
        if status != 200:
            raise Failed(f"{method or ('GET' if body is None else 'POST')} {path}: {status} {got}")
        return got

    def rule(self, kind: str, **kw) -> str:
        """Saves a rule and chooses it for sending."""
        rule = ({"kind": "system", "level": "error"} if kind == "system" else
                {"kind": "activity", "type": kind, "zone": None, "days": list(range(7)), "start": 0, "end": 0,
                 "source": "all"})
        made = self.ask("/api/alerts/rules", {**rule, "cooldown": 5, "enabled": True, **kw})
        self.ask(f"/api/alerts/delivery/rules/{made['id']}", {"send": True}, "PUT")
        return made["id"]

    def unsend(self, rule_id: str) -> None:
        self.ask(f"/api/alerts/delivery/rules/{rule_id}", {"send": False}, "PUT")

    def address(self, webhook: str) -> dict:
        now = self.ask("/api/alerts/delivery")
        return self.ask("/api/alerts/delivery", {
            "address": f"http://{HA_IP}:8123/api/webhook/{webhook}", "token": None, "format": "json", "enabled": True,
            "version": now.get("version")}, "PUT")

    def test_button(self) -> dict:
        self.ask("/api/alerts/delivery/test", {})
        return until(lambda: (r := self.ask("/api/alerts/delivery")) and not r["testing"] and r, 30) or {}

    def say(self, node: str, sensor: str, kind: str, metadata: dict, *, zone=None, real=False) -> None:
        """An event from a node, over MQTT with TLS and the node's account."""
        from signalweave_events import make_event
        e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=datetime.now(timezone.utc),
                       adapter="trial", synthetic=not real, event_id=f"ha-{uuid.uuid4().hex[:16]}",
                       metadata=metadata, zone=zone)
        self.nodes[node].publish(f"signalweave/v1/{node}/events", json.dumps(e.to_dict()), qos=1).wait_for_publish(10)

    def health(self, node: str, sensor: str, state: str, *, real=False) -> None:
        """Said now, and again every minute from now on."""
        self.beats[node, sensor] = state, real
        self.say(node, sensor, "sensor.health", {"state": state}, real=real)

    def beat(self) -> None:
        while not self.over.wait(60):
            for (node, sensor), (state, real) in list(self.beats.items()):
                self.say(node, sensor, "sensor.health", {"state": state}, real=real)

    def connect_nodes(self, *names: str) -> None:
        import paho.mqtt.client as mqtt
        for name in names:
            c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=name, protocol=mqtt.MQTTv5)
            c.username_pw_set(name, (self.secrets / f"{name}.password").read_text().strip())
            c.tls_set(ca_certs=str(self.secrets / "ca.crt"))
            c.connect("127.0.0.1", MQTT_PORT)
            c.loop_start()
            self.nodes[name] = c
        threading.Thread(target=self.beat, daemon=True).start()

    # Home Assistant
    def ha_run(self, *env: str) -> None:
        self.podman("run", "-d", "--name", "ha", "--network", "swha", "--ip", HA_IP, "--dns", HERE,
                    "--dns-search", ".", *(x for e in env for x in ("-e", e)),
                    "-p", f"127.0.0.1:{HA_PORT}:8123", "-v", f"{self.ha}:/config", HA_IMAGE)

    def ha_url(self, path: str) -> str:
        return f"http://127.0.0.1:{HA_PORT}{path}"

    def ha_up(self, path="/api/onboarding", seconds=120) -> None:
        def there():
            try:
                return request(self.ha_url(path), timeout=3)[0] in (200, 401, 404)
            except OSError:
                return False
        if not until(there, seconds):
            raise Failed("Home Assistant does not answer")

    def ha_ask(self, path: str, body=None, *, headers=None, wanted=(200, 201), method=None):
        status, got = request(self.ha_url(path), body, method=method,
                              headers={"Authorization": f"Bearer {self.token}", **(headers or {})}, timeout=30)
        if status == 401 and self.refresh:
            self.ha_token({"grant_type": "refresh_token", "refresh_token": self.refresh})
            return self.ha_ask(path, body, headers=headers, wanted=wanted, method=method)
        if status not in wanted:
            raise Failed(f"Home Assistant: {path}: {status} {got}")
        return got

    def ha_token(self, form: dict) -> None:
        from urllib.parse import urlencode
        status, got = request(self.ha_url("/auth/token"), urlencode({**form, "client_id": self.ha_url("/")}).encode())
        if status != 200:
            raise Failed(f"no token from Home Assistant: {got}")
        self.token, self.refresh = got["access_token"], got.get("refresh_token", self.refresh)

    def onboard(self) -> None:
        """What a person does on the first pages. Analytics stay off: the page is left as it is."""
        got = self.ha_ask("/api/onboarding/users", {"client_id": self.ha_url("/"), "name": "Trial", "language": "en",
                                                    "username": "trial", "password": uuid.uuid4().hex})
        self.ha_token({"grant_type": "authorization_code", "code": got["auth_code"]})
        self.ha_ask("/api/onboarding/core_config", {})
        self.ha_ask("/api/onboarding/analytics", {})
        self.ha_ask("/api/onboarding/integration", {"client_id": self.ha_url("/"), "redirect_uri": self.ha_url("/")})

    def running(self) -> bool:
        try:
            return self.ha_ask("/api/config")["state"] == "RUNNING"
        except (OSError, Failed):
            return False

    def states(self) -> dict[str, dict]:
        return {s["entity_id"]: s for s in self.ha_ask("/api/states")}

    def ours(self) -> dict[str, str]:
        """The states of the entities that came by MQTT, by the last part of their name."""
        return {i.split(".")[1].removeprefix("signalweave_"): s["state"] for i, s in self.states().items()
                if i.split(".")[0] in ("sensor", "binary_sensor") and i.split(".")[1].startswith("signalweave_")}

    def pushed(self) -> list[dict]:
        path = self.w / "pushed"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def last_run(self) -> str | None:
        return self.states()["automation.signalweave_alert"]["attributes"]["last_triggered"]

    def came_back(self) -> float | None:
        """When core found the receiver taking connections again, from what it stores of what was due then."""
        with closing(sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=5)) as db:
            row = db.execute("SELECT value FROM settings WHERE key='alert_delivery_state'").fetchone()
        kept = row and json.loads(row[0]).get("kept")
        return datetime.fromisoformat(kept[1]).timestamp() - 24 * 3600 if kept else None

    def next_push(self, seconds: float) -> str | None:
        """The message that comes within this time, else None."""
        got = until(lambda: self.pushed()[self.read:], seconds)
        if not got:
            return None
        self.read += 1
        return got[0]["message"]

    def automation(self, name: str, doc: str, after: str) -> None:
        """Take one from a guide, as the editor of the page does."""
        self.ha_ask(f"/api/config/automation/config/{name}", json.loads(self.podman(
            "exec", "-i", "ha", "python3", "-c",
            "import json, sys, yaml; print(json.dumps(yaml.safe_load(sys.stdin)))", input=self.block(doc, after))))

    def has_value(self) -> str:
        """The condition of docs/DEPLOYMENT.md for an automation that acts on presence, as Home Assistant sees it."""
        text = (ROOT / "docs/DEPLOYMENT.md").read_text()
        template = re.search(r"condition \(template\): `(.*?)`", text)[1]
        return str(self.ha_ask("/api/template", {"template": template}))

    def block(self, doc: str, after: str) -> str:
        """The first yaml block of a guide below a line that begins with `after`."""
        text = (ROOT / doc).read_text()
        return re.search(r"^```yaml\n(.*?)^```", text[text.index(f"\n{after}"):], re.S | re.M)[1]


def seed(t: Trial, now: datetime) -> None:
    """A simulated camera that has reported its zone for three hours: a new zone is not sent."""
    from signalweave_api.auth import AuthStore
    from signalweave_core import CoreService
    from signalweave_events import make_event
    AuthStore(str(t.w / "db/auth.db")).set_user("admin", PASSWORD, "admin")
    core, n = CoreService(str(t.db), node_rate=0), 0

    def put(when, sensor, kind, metadata, zone=None):
        nonlocal n
        n += 1
        e = make_event(sensor_id=sensor, node_id="porch", event_type=kind, when=when, adapter="trial", synthetic=True,
                       event_id=f"seed-{n:08d}", metadata=metadata, zone=zone)
        if core.ingest(json.dumps(e.to_dict()), when + timedelta(seconds=1)) != "accepted":
            raise Failed(f"seed: {kind} was not accepted")
    for back in range(185, 0, -5):
        when = now - timedelta(minutes=back)
        for sensor, zone in (("porch-cam", "Porch"), ("back-cam", "Yard")):
            if back in (185, 125, 65, 5):
                put(when, sensor, "sensor.adapter", {"adapter": "vision", "version": "1.0", "synthetic": True,
                                                     "vision_events": True, "vehicle_events": True})
                put(when, sensor, "sensor.zones", {"polygon": [0.0, 0.0, 0.5, 0.0, 0.5, 0.5]}, zone)
            put(when, sensor, "sensor.health", {"state": "ok"})
    core.close()


def trial(t: Trial, wait: bool) -> None:
    check = t.check
    check.step("images, secrets, broker, Home Assistant")
    broker = re.search(r"SW_BROKER_IMAGE:-([^}]+)\}", (ROOT / "compose.secure.yml").read_text())[1]
    for image in (HA_IMAGE, broker):
        if t.podman("images", "-q", image).strip() == "":
            t.podman("pull", "-q", image)
    t.run(sys.executable, ROOT / "scripts/init_secrets.py", t.secrets, "--node", "porch", "--node", "yard",
          "--host", HERE, "--host", BROKER_IP)
    seed(t, datetime.now(timezone.utc))
    (t.w / "resolv.conf").write_text(f"nameserver {HERE}\n")
    t.podman("network", "create", "--internal", "--disable-dns", "--subnet", NET, "--interface-name", BRIDGE, "swha")
    mounts = [f"{ROOT}/infrastructure/docker/mosquitto.secure.conf:/etc/mosquitto/mosquitto.conf:ro"]
    mounts += [f"{t.secrets}/{n}:/etc/mosquitto/{n}:ro" for n in ("passwd", "acl")]
    mounts += [f"{t.secrets}/{n}:/etc/mosquitto/certs/{n}:ro" for n in ("ca.crt", "broker.crt", "broker.key")]
    t.podman("run", "-d", "--name", "mqtt", "--network", "swha", "--ip", BROKER_IP, "--user", "1883:1883",
             "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "-p", f"127.0.0.1:{MQTT_PORT}:8883",
             *(x for p in ("/tmp", "/mosquitto/data", "/mosquitto/log", "/var/lib/mosquitto:mode=1777")
               for x in ("--tmpfs", p)),
             *(x for m in mounts for x in ("-v", m)), broker,
             "/usr/sbin/mosquitto", "-c", "/etc/mosquitto/mosquitto.conf")
    t.podman("unshare", "--rootless-netns", "ip", "addr", "add", f"{HERE}/24", "dev", BRIDGE)
    t.start("inside", [sys.executable, __file__, "--inside", t.w], netns=True)
    if not until(lambda: (t.w / "inside-ready").exists(), 20):
        raise Failed("the resolver did not start")
    t.dashboard()
    t.api("token-api", HERE, TOKEN_API_PORT, netns=True)
    token = t.ask("/api/tokens", {"name": "Home Assistant", "view": "viewer", "events": False, "days": 7,
                                  "password": PASSWORD})["token"]
    rest = t.block("docs/DEPLOYMENT.md", "### Example: a sensor in Home Assistant").replace("<server>", HERE)
    checked = rest.replace("rest:\n", "").replace("    verify_ssl: false\n", "").replace("by the API", "checked")
    (t.ha / "configuration.yaml").write_text("default_config:\nautomation: !include automations.yaml\n"
                                            "counter:\n  probe:\n" + rest + checked)
    (t.ha / "automations.yaml").write_text("[]\n")
    (t.ha / "secrets.yaml").write_text(f'signalweave_token: "Bearer {token}"\n')
    t.ha_run()
    t.ha_up()
    t.onboard()
    if not until(t.running, 120):
        raise Failed("Home Assistant did not finish its start")
    check(t.podman("exec", "ha", "ip", "route").count("\n") == 1 and "default" not in
          t.podman("exec", "ha", "ip", "route"), "Home Assistant has no way out", t.ha_ask("/api/config")["version"])

    mqtt_states(t)
    webhook(t)
    api_token(t)
    if wait:
        problem_ends(t)
        core_away(t)
    names = sorted({x.split()[1] for x in (t.w / "names").read_text().splitlines() if x.startswith(f"{HA_IP} ")})
    tell("\nHome Assistant asked for these names, and got no answer: " + (", ".join(names) or "none"))


def expected(t: Trial) -> dict[str, str]:
    """What the states have to say, worked out from what the API answers."""
    summary, attention = t.ask("/api/summary?days=1&source=real"), t.ask("/api/attention")
    today = f"{datetime.now(timezone.utc):%Y-%m-%d}"
    sensors = t.ask("/api/sensors")
    counts, beside = attention["counts"], attention["advisories"]
    arrived = summary["arrivals_by_day"].get(today, 0)
    seen = summary["coverage"]["days"].get(today, summary["coverage"])
    return {"vehicle_arrivals_today": str(arrived) if arrived or seen["watched_s"] else "unknown",
            "cameras_watched_today": seen["state"],
            "vehicles_present": str(summary["vehicles_present"]),
            "silent_real_sensors": str(sum(bool(s["stale"]) for s in sensors.values() if not s["synthetic"])),
            "problems_needing_attention": str(counts["error"]), "warnings": str(counts["warning"]),
            "nodes_and_sensors_in_maintenance": str(counts["maintenance"]),
            "nodes_restarting_in_a_loop": str(sum(a["cause"] == "restart_loop" for a in beside)),
            "advisories_worth_a_look": str(len(beside)),
            "needs_attention": "on" if counts["error"] or counts["warning"] or beside else "off"}


def agrees(t: Trial, what: str, **more: str) -> None:
    """The states come every 60 s, so they may be that much behind."""
    want: dict = {}
    seen: dict = {}

    def same():
        want.clear(), seen.clear()
        want.update(expected(t) | more)
        seen.update(t.ours())
        return all(seen.get(k) == v for k, v in want.items())
    good = until(same, SHOWN_AFTER, 3)
    t.check(good, what, " ".join(f"{k}={v}" for k, v in seen.items()) if good else
            {k: (seen.get(k), v) for k, v in want.items() if seen.get(k) != v})


def mqtt_states(t: Trial) -> None:
    check = t.check
    check.step("MQTT states, as in docs/DEPLOYMENT.md")
    t.connect_nodes("porch", "yard")
    t.health("porch", "porch-cam", "ok")
    t.health("porch", "back-cam", "ok")
    t.core()

    def add(ca: str) -> dict:
        flow = t.ha_ask("/api/config/config_entries/flow", {"handler": "mqtt"})
        more = {"set_ca_cert": ca, "set_client_cert": False, "tls_insecure": False, "transport": "tcp"}
        if ca == "custom":
            mark = uuid.uuid4().hex
            more["certificate"] = t.ha_ask(
                "/api/file_upload", (f'--{mark}\r\nContent-Disposition: form-data; name="file"; filename="ca.crt"\r\n'
                                     f"Content-Type: application/x-x509-ca-cert\r\n\r\n"
                                     f"{(t.secrets / 'ca.crt').read_text()}\r\n--{mark}--\r\n").encode(),
                headers={"Content-Type": f"multipart/form-data; boundary={mark}"})["file_id"]
        return t.ha_ask(f"/api/config/config_entries/flow/{flow['flow_id']}", {
            "broker": BROKER_IP, "port": 8883, "protocol": "5", "username": "homeassistant",
            "password": (t.secrets / "homeassistant.password").read_text().strip(), "other_settings": more})
    got = add("auto")
    check(got["type"] == "form" and got["errors"], "without our CA certificate it does not connect", got.get("errors"))
    got = add("custom")
    check(got["type"] == "create_entry", "with secrets/ca.crt it connects over TLS with an account of its own",
          got.get("errors") or "")
    seen = until(lambda: len(x := t.ours()) >= 11 and "unavailable" not in x.values() and x, SHOWN_AFTER) or t.ours()
    check(len(seen) == 11, "the 11 entities are there", len(seen))
    agrees(t, "with a simulated camera only, arrivals today are unknown and the rest agrees with the API",
           vehicle_arrivals_today="unknown", cameras_watched_today="unknown", data_source="simulated only")
    early = t.states().get("sensor.vehicles_in_24_hours_by_the_api", {}).get("state")
    check(early == "unavailable", "the sensor with an API token says 'unavailable' then, not 0", early)
    # a real camera from now on; the rest of this is checked later
    t.say("yard", "yard-cam", "sensor.adapter", {"adapter": "vision", "version": "1.0", "synthetic": False,
                                                 "vision_events": True, "vehicle_events": True}, real=True)
    t.health("yard", "yard-cam", "ok", real=True)


def webhook(t: Trial) -> None:
    check = t.check
    check.step("the webhook of docs/ALERTS.md: the test button")
    t.automation("trial", "docs/ALERTS.md", "### Home Assistant")
    entity = until(lambda: t.states().get("automation.signalweave_alert"), 20)
    check(entity and entity["state"] == "on", "Home Assistant takes the automation as it is written")
    t.address(WEBHOOK)
    got = t.test_button()
    ran = until(t.last_run, 10)
    log = (t.ha / "home-assistant.log").read_text()
    check(got.get("result", {}).get("reason", "?") is None and ran and "notify" not in log,
          "with no phone the automation runs, sends nothing and logs no error")
    reached = datetime.fromisoformat(ran).timestamp() if ran else time.time()  # just after the first contact
    t.ha_ask("/api/mobile_app/registrations", {
        "app_id": "trial", "app_name": "Trial", "app_version": "1", "device_name": "Phone", "device_id": "trial-phone",
        "manufacturer": "none", "model": "none", "os_name": "none", "os_version": "1", "supports_encryption": False,
        "app_data": {"push_token": "none", "push_url": f"http://{HERE}:{PUSH_PORT}/push"}})
    check(until(lambda: "mobile_app_phone" in str(t.ha_ask("/api/services")), 20), "a phone is registered")
    t.test_button()
    message = t.next_push(20)
    check(message == "This is a test.", "the test button reaches the phone's service", message)
    check(t.last_run() != ran, "Home Assistant's own record says that the automation ran", t.last_run())

    request(t.ha_url(f"/api/webhook/{WEBHOOK}"), {"id": "x", "test": False, "alerts": [
        {"kind": "storage", "count": 1, "error": True, "simulated": 0}]})
    check((message := t.next_push(10)) == "The server cannot store events.",
          "the message for a full disk (sent by this script, not by core) can be read", message)

    check.step("a rule, with the dashboard closed")
    t.rule("vision.vehicle.entered", zone="Porch")
    yard = t.rule("vision.vehicle.entered", zone="Yard")
    time.sleep(1)
    t.stop("dashboard"), t.stop("token-api")
    t.say("porch", "porch-cam", "vision.vehicle.entered", {"track_id": "a1", "category": "car"}, zone="Porch")
    said = time.monotonic()
    message = t.next_push(180)
    waited = (t.pushed()[t.read - 1]["at"] if message else time.time()) - reached
    check(waited >= 119, "the first alert waits until core has reached it for 2 minutes",
          f"{waited:.0f} s after Home Assistant ran it for the first test")
    check(message is not None and "in Porch: 1 (simulated)." in message and "more" not in message,
          f"an arrival reaches the phone's service ({time.monotonic() - said:.0f} s)", message)
    t.dashboard()
    t.api("token-api", HERE, TOKEN_API_PORT, netns=True)
    system = t.rule("system")
    t.say("porch", "back-cam", "vision.vehicle.entered", {"track_id": "b1", "category": "car"}, zone="Yard")
    t.health("porch", "back-cam", "failed")
    message = t.next_push(75)
    check(message is not None and "in Yard: 1 (simulated)." in message and "There may have been more." in message,
          "from a camera that failed meanwhile it says that there may have been more", message)

    check.step("a problem")
    if "roblem" not in (message or ""):
        message = t.next_push(150)
    check(message is not None and "roblem" in message, "a problem reaches the phone's service", message)
    agrees(t, "the states show the problem", needs_attention="on", problems_needing_attention="1")
    t.health("porch", "back-cam", "ok")
    t.mended = time.monotonic()
    t.unsend(yard)

    check.step("quiet hours")
    minute = datetime.now(timezone.utc).hour * 60 + datetime.now(timezone.utc).minute
    t.ask("/api/alerts/quiet", {"quiet": {"start": (minute - 60) % 1440, "end": (minute + 60) % 1440}}, "PUT")
    t.unsend(system)
    left, system = t.rule("vision.vehicle.exited", zone="Porch"), t.rule("system")
    time.sleep(1)
    t.say("porch", "porch-cam", "vision.vehicle.exited", {"track_id": "a1", "category": "car"}, zone="Porch")
    t.health("porch", "gate", "failed")
    check(until(lambda: t.ask("/api/attention")["counts"]["error"] == 2, 150), "another problem stands in quiet hours")
    check(t.next_push(45) is None, "nothing is sent in quiet hours")
    t.ask("/api/alerts/quiet", {"quiet": None}, "PUT")
    message = t.next_push(60)
    check(message is not None and "roblem" in message and "Porch" not in message,
          "when they end the problem that still stands is sent, and the activity is not", message)
    t.unsend(left)

    check.step("a real camera (made up) in the states")
    t.stop("core")  # started again it looks for new cameras at once, else every 5 minutes
    t.core()
    known = until(lambda: t.ours().get("vehicle_arrivals_today") == "0", SHOWN_AFTER, 3)
    check(known, "once a real camera watches, arrivals today turn from unknown to 0",
          t.ours().get("vehicle_arrivals_today"))
    for track in ("c1", "c2"):
        t.say("yard", "yard-cam", "vision.vehicle.entered", {"track_id": track, "category": "car"}, real=True)
    t.say("yard", "yard-cam", "vision.vehicle.exited", {"track_id": "c1", "category": "car"}, real=True)
    t.say("yard", "door", "presence.enrolled_device", {"enrollment_ref": "trial-one", "present": True}, real=True)
    agrees(t, "two arrivals and one departure agree with the API", vehicle_arrivals_today="2", vehicles_present="1",
           cameras_watched_today="partly", data_source="mixed", trial_one_home="on")

    check.step("a wrong webhook id")
    t.address("another-id")
    got = t.test_button()
    check(got.get("result", {}).get("reason", "?") is None and t.next_push(10) is None,
          "a wrong id is accepted and nothing arrives", got.get("result", {}).get("status"))
    codes = {i: request(t.ha_url(f"/api/webhook/{i}"))[0] for i in (WEBHOOK, "another-id")}
    check(codes == {WEBHOOK: 405, "another-id": 200}, "a GET tells them apart: 405 if the id exists, 200 if not", codes)

    check.step("Home Assistant stopped and started")
    t.address(WEBHOOK)
    t.ha_ask("/api/config/automation/config/probe", {
        "alias": "Probe", "mode": "queued", "max": 1000,
        "triggers": [{"trigger": "webhook", "webhook_id": "probe", "allowed_methods": ["POST"], "local_only": True}],
        "actions": [{"action": "counter.increment", "target": {"entity_id": "counter.probe"}}]})
    until(lambda: "automation.probe" in t.states(), 20)
    t.rule("vision.person.entered")
    before = t.ours()
    t.podman("stop", "-t", "60", "ha")
    t.say("porch", "porch-cam", "vision.person.entered", {"track_id": "p1"}, zone="Porch")

    def tried(times):
        return until(lambda: (r := t.ask("/api/alerts/delivery"))["failures"] >= times and r, 150)
    got = tried(2)
    check(bool(got) and got["result"]["reason"] in ("connection", "timeout"), "while it is off core tries again",
          got and got["result"])
    # so that the next try, a minute after that one, comes while Home Assistant starts
    ago = (datetime.now(timezone.utc) - datetime.fromisoformat(got["result"]["at"])).total_seconds()
    time.sleep(max(0.0, 60 - 5 - ago))
    t.podman("start", "ha")
    began, wall, answers, ready, connected = time.monotonic(), time.time(), [], None, None
    while time.monotonic() - began < 120 and (ready is None or answers[-1][0] < ready + 5):
        if ready is None and t.running():
            ready = time.monotonic() - began
        try:
            status = request(t.ha_url("/api/webhook/probe"), {}, timeout=3)[0]
        except OSError:
            status = None
        answers.append((time.monotonic() - began, status))
        connected = connected or t.came_back()
        time.sleep(0.2)
    first = next((at for at, status in answers if status == 200), 0)
    took = [at for at, status in answers if status == 200]
    accepted = len(took)
    time.sleep(1)
    ran = int(float(t.states()["counter.probe"]["state"]))
    check(ran, "started again it takes messages", f"started after {ready or 0:.0f} s")
    tell(f"   until then it answers 200 (from {first:.1f} s on) and drops the message: {accepted - ran} of {accepted} "
         "tries were lost")
    back = until(lambda: (x := t.ours()) and all(x.get(k) == v for k, v in before.items()), 20)
    check(back, "after its start the states are back at once (retained messages)")
    connected = connected or until(t.came_back, 60)
    message = t.next_push(240)
    check(message is not None and "in Porch: 1 (simulated)." in message, "the message that waited arrives", message)
    what = "core connected during the start, when a message would have been lost, and waited 2 minutes"
    # the probes run in order, so the ones that were dropped are the first
    lost = took[accepted - ran - 1] if accepted > ran else 0
    if not connected or not first <= connected - wall <= lost:
        check.skip(what, f"messages were lost from {first:.1f} to {lost:.1f} s after the start; core connected at "
                         f"{connected and round(connected - wall, 1)}")
    elif message is not None:
        waited = t.pushed()[t.read - 1]["at"] - connected
        check(118 <= waited < 140, what,
              f"connected {connected - wall:.1f} s after the start, sent {waited:.0f} s later")


def api_token(t: Trial) -> None:
    check = t.check
    check.step("a read-only API token in a REST sensor, as in docs/DEPLOYMENT.md")
    name, other = "sensor.vehicles_in_24_hours_by_the_api", "sensor.vehicles_in_24_hours_checked"

    def look():
        t.ha_ask("/api/services/homeassistant/update_entity", {"entity_id": [name, other]})
        return t.states().get(name, {}).get("state")
    got = until(lambda: look() == "2", 40, 3)
    check(got, "the sensor reads what the API says", look())
    check(other not in t.states() and "CERTIFICATE_VERIFY_FAILED" in t.podman(
        "exec", "ha", "sh", "-c", "cat /config/home-assistant.log"),
          "with verify_ssl left on, Home Assistant refuses the server's certificate")


def problem_ends(t: Trial) -> None:
    t.check.step("the end of a problem (10 minutes after its cause is gone)")
    until(lambda: t.ask("/api/attention")["counts"]["error"] == 1, 660 - (time.monotonic() - t.mended), 5)
    agrees(t, "its end is seen in the states", problems_needing_attention="1")
    t.check(t.next_push(40) is None, "no message says that a problem is over")


def core_away(t: Trial) -> None:
    check = t.check
    check.step("core stopped for more than 10 minutes")
    states = t.ours()
    t.automation("silent", "docs/DEPLOYMENT.md", "### Presence does not end by itself")
    check(until(lambda: t.states().get("automation.signalweave_is_silent", {}).get("state") == "on", 20),
          "Home Assistant takes the automation for a silent core as it is written")
    check(t.has_value() == "True", "the condition for presence holds while core runs", t.has_value())
    t.stop("core")
    stopped = time.monotonic()
    ours = [k for k in states if k != "trial_one_home"]
    time.sleep(480)
    check(t.ours() == states, "8 minutes after core stopped the old values are still shown")
    gone = until(lambda: (x := t.ours()) and all(x[k] == "unavailable" for k in ours), 180, 2)
    check(gone, f"{(time.monotonic() - stopped) / 60:.1f} minutes after core stopped all are unavailable", t.ours())
    check(t.ours()["trial_one_home"] == "on", "but presence stays as it was")
    check(t.has_value() == "False", "the condition for presence no longer holds", t.has_value())
    message = t.next_push(150)
    check(message is not None and "Presence may be out of date" in message, "and the automation says so", message)
    t.podman("rm", "-f", "-t", "60", "ha")
    t.ha_run()
    t.ha_up("/api/")
    until(t.running, 120)
    time.sleep(10)
    seen = t.ours()
    check(all(seen.get(k) == "unavailable" for k in ours),
          "Home Assistant started anew does not show old values as new", seen)
    check(seen.get("trial_one_home") == "on" and t.has_value() == "False",
          "presence is back as it was, and the condition still does not hold", seen.get("trial_one_home"))
    t.core()
    agrees(t, "core started again: the states are back", vehicle_arrivals_today="2")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-wait", action="store_true")
    ap.add_argument("--inside", type=Path)
    a = ap.parse_args()
    if a.inside:
        inside(a.inside)
        return 0
    for tool in ("podman", "slirp4netns", "openssl", "ip", "unshare"):
        if not shutil.which(tool, path=os.environ["PATH"] + ":/usr/sbin:/sbin"):
            print(f"FAIL: {tool} is not installed")
            return 1
    sys.path[:0] = [str(ROOT / p) for p in PATHS]
    if keep := os.environ.get("SW_KEEP_LOGS"):
        try:
            Path(keep).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"FAIL: SW_KEEP_LOGS: {exc}")
            return 1
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(130))
    check, folder = Checks(), Path(tempfile.mkdtemp(prefix="swha."))
    t = None
    try:
        t = Trial(folder, check)
        trial(t, not a.no_wait)
    except Exception as exc:  # noqa: BLE001 - whatever it is, the run has failed, and is cleaned up
        traceback.print_exc()
        check(False, f"the run was cut off: {type(exc).__name__}: {exc}")
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):  # a second one must not cut the cleaning up short
            signal.signal(sig, signal.SIG_IGN)
        left = cleanup(t, folder)
    if left:
        check(False, f"left behind: {left}")
    tell(f"\n{'PASS' if not check.bad else 'FAIL'}: {check.good} checks passed, {len(check.bad)} failed"
         + (f", {len(check.not_run)} NOT RUN" if check.not_run else "")
          + (" (the long waits were left out)" if a.no_wait else "") + f", {time.monotonic() - check.began:.0f} s")
    for text in check.bad:
        tell(f"  failed: {text}")
    return bool(check.bad)


def cleanup(t: Trial | None, folder: Path) -> str:
    """Ends what this run started, and removes its store, each step whatever became of the others. What is left, if
    anything."""
    def step(what: str, do, *args, **kw) -> None:
        try:
            do(*args, **kw)
        except Exception as exc:  # noqa: BLE001 - said, and the next step comes all the same
            tell(f"clean-up, {what}: {type(exc).__name__}: {exc}")

    def logs(name: str) -> None:
        with (t.logs / name).open("a") as log:
            subprocess.run(["podman", "logs", name], env=t.env, stdout=log, stderr=log, timeout=60)

    if t is not None:
        t.over.set()
        for name, c in t.nodes.items():
            step(name, c.disconnect)
            step(name, c.loop_stop)
        for name in list(t.procs):
            step(name, t.stop, name)
        for name in ("ha", "mqtt"):
            step(f"logs of {name}", logs, name)
        if keep := os.environ.get("SW_KEEP_LOGS"):
            for path in (*t.logs.glob("*"), folder / "names", folder / "pushed", t.ha / "home-assistant.log"):
                if path.exists():
                    step("logs", shutil.copy, path, keep)
        for cmd in (["rm", "-f", "-t", "5", "-a"], ["network", "rm", "-f", "swha"],
                    ["unshare", "rm", "-rf", str(t.home / ".local"), str(t.ha)]):
            step(" ".join(cmd[:2]), t.run, "podman", *cmd, wanted=None, timeout=120)

    def ours() -> list[int]:
        """By their HOME, which nothing else has."""
        found = []
        for p in Path("/proc").glob("[0-9]*/environ"):
            try:
                if f"HOME={folder}/home".encode() in p.read_bytes().split(b"\0"):
                    found.append(int(p.parent.name))
            except OSError:
                pass
        return found
    for sig in (signal.SIGTERM, signal.SIGKILL):  # podman's own helpers, such as the one that keeps its namespace
        for pid in ours():
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        until(lambda: not ours(), 5)
    shutil.rmtree(folder, ignore_errors=True)
    return " ".join([*(f"process {p}" for p in ours()), *([str(folder)] if folder.exists() else [])])


if __name__ == "__main__":
    sys.exit(main())
