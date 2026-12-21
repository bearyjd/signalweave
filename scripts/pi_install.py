"""Install a SignalWeave edge under the current Linux account. See docs/PI-OPERATIONS.md."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import platform
import pwd
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import venv
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
PARTS = ("apps/edge", "packages/event-schema", "packages/plugin-sdk", "packages/analytics",
         "adapters/gps", "adapters/environment", "adapters/sdr", "adapters/vision")
NODE = re.compile(r"[a-z][a-z0-9-]{0,40}")
RELEASE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}")


def check_node(name):
    if not NODE.fullmatch(name) or name in {"core", "state", "homeassistant"}:
        raise ValueError("invalid or reserved node name")
    return name


def source_files(base=SOURCE):
    yield base / "scripts/pi_install.py"
    for part in PARTS:
        for path in sorted((base / part).rglob("*")):
            if path.suffix in (".py", ".json") and path.is_file():
                if path.is_symlink():
                    raise ValueError("refusing a linked source file")
                yield path


def probe():
    usb = Path("/sys/bus/usb/devices")
    radio = False
    for vendor in usb.glob("*/idVendor"):
        with contextlib.suppress(OSError):
            if (vendor.read_text().strip(), vendor.with_name("idProduct").read_text().strip()) == ("2cf0", "5250"):
                radio = True
    return {"arch": platform.machine(), "camera_candidate": Path("/dev/video0").exists(),
            "gps_candidate": Path("/dev/gps0").exists(), "pps_device": Path("/dev/pps0").exists(),
            "bladerf_micro": radio, "systemd": bool(shutil.which("systemctl")),
            "linger": (Path("/var/lib/systemd/linger") / pwd.getpwuid(os.getuid()).pw_name).exists(),
            "free_mib": shutil.disk_usage(Path.home()).free // 2**20}


def replace(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def unit(node):
    check_node(node)
    return f"""[Unit]
Description=SignalWeave edge {node}
After=network-online.target

[Service]
Type=exec
UMask=0077
ExecStart=/usr/bin/python3 -I %h/.local/share/signalweave/{node}/current/scripts/pi_install.py run --node {node}
Restart=on-failure
RestartSec=5
RestartPreventExitStatus=78
NoNewPrivileges=yes

[Install]
WantedBy=default.target
"""


def point(root, slot, release):
    if not RELEASE.fullmatch(release):
        raise ValueError("invalid release")
    tmp = root / (slot + ".new")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to("releases/" + release)
    tmp.replace(root / slot)


def selected(root, slot):
    link = root / slot
    if not link.is_symlink():
        if link.exists():
            raise ValueError("expected a release link")
        return None
    target = os.readlink(link)
    if not target.startswith("releases/") or not RELEASE.fullmatch(target[9:]):
        raise ValueError("invalid release link")
    return target[9:]


def source_digest(base, files):
    digest = hashlib.sha256()
    for path in files:
        digest.update(str(path.relative_to(base)).encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def runtime(root, release, node, *, initial_address=None):
    directory = root / "releases" / release
    if directory.is_symlink() or (root / "releases").is_symlink():
        raise ValueError("expected a local release directory")
    cfg = json.loads((directory / "runtime.json").read_text())
    binding = initial_address or json.loads((root / "broker.json").read_text())
    if binding != {"broker": cfg["broker"], "port": cfg["port"]}:
        raise ValueError("release broker differs from enrollment")
    if cfg["source"] != source_digest(directory, source_files(directory)):
        raise ValueError("damaged release")
    python = cfg["python"]
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "USER", "XDG_RUNTIME_DIR")}
    env.update(PYTHONPATH=os.pathsep.join(str(directory / p) for p in PARTS), PYTHONNOUSERSITE="1",
               PYTHONDONTWRITEBYTECODE="1", SW_MQTT_HOST=cfg["broker"], SW_MQTT_PORT=str(cfg["port"]),
               SW_NODE_ID=node, SW_MQTT_USER=node, SW_MQTT_PASSWORD_FILE=str(root / "mqtt.password"),
               SW_MQTT_CAFILE=str(root / "ca.crt"), SW_SPOOL_PATH=str(root / "spool.db"))
    return python, env


def validate(root, release, node):
    python, env = runtime(root, release, node)
    ssl.create_default_context(cafile=env["SW_MQTT_CAFILE"])
    if not (root / "mqtt.password").read_bytes().strip():
        raise ValueError("empty node password")
    code = """
import sys, jsonschema, paho.mqtt.client
from signalweave_edge.config import load, build_adapters
from signalweave_edge.main import main
cfg = load(sys.argv[1], {})
if cfg.node_id != sys.argv[2] or cfg.clock != 'real' or cfg.profile != 'production':
    raise ValueError('node identity, real clock and production privacy are required')
build_adapters(cfg)
"""
    subprocess.run([python, "-P", "-c", code, str(root / "edge.toml"), node], cwd=root, env=env,
                   check=True, capture_output=True, timeout=45)


def check_settings(args):
    if not args.release or not RELEASE.fullmatch(args.release):
        raise ValueError("supply a release name")
    if not args.broker or not re.fullmatch(r"[A-Za-z0-9.:_-]{1,253}", args.broker) or not 1 <= args.port <= 65535:
        raise ValueError("a broker and valid TLS port are required")


def stage(root, args):
    dest = root / "releases" / args.release
    if dest.is_symlink() or dest.parent.is_symlink():
        raise ValueError("expected a local release directory")
    files = list(source_files())
    python = str(args.python.absolute()) if args.python else str(dest / "venv/bin/python")
    cfg = {"broker": args.broker, "port": args.port, "python": python, "source": source_digest(SOURCE, files)}
    if dest.exists():
        if json.loads((dest / "runtime.json").read_text()) != cfg:
            raise ValueError("release already exists with different content or settings")
        for path in files:
            if (dest / path.relative_to(SOURCE)).read_bytes() != path.read_bytes():
                raise ValueError("installed source differs")
        return
    dest.mkdir(parents=True)
    try:
        for path in files:
            target = dest / path.relative_to(SOURCE)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        if not args.python:
            venv.create(dest / "venv", with_pip=bool(args.wheels), system_site_packages=True)
            if args.wheels:
                subprocess.run([python, "-m", "pip", "install", "--no-index", "--only-binary=:all:",
                                "--find-links", str(args.wheels.absolute()), "paho-mqtt>=2", "jsonschema>=4.20"],
                               check=True)
        replace(dest / "runtime.json", json.dumps(cfg).encode())
    except BaseException:
        shutil.rmtree(dest)
        raise


def systemctl(*args):
    subprocess.run(["systemctl", "--user", *args], check=True, timeout=60)


def restart(service):
    systemctl("restart", service)
    time.sleep(3)
    systemctl("is-active", "--quiet", service)


def install(args):
    node = check_node(args.node)
    root = Path.home() / ".local/share/signalweave" / node
    service = f"signalweave-edge-{node}.service"
    path = Path.home() / ".config/systemd/user" / service
    if args.action == "install":
        check_settings(args)
    if args.action != "run":
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise ValueError("node directory must be private and owned by this account")
    for name in ("edge.toml", "broker.json", "ca.crt", "mqtt.password", "install.lock"):
        if (root / name).is_symlink():
            raise ValueError("linked enrollment file")
    if args.action == "run":
        current = selected(root, "current")
        if not current:
            raise ValueError("no active release")
        validate(root, current, node)
        python, env = runtime(root, current, node)
        os.chdir(root)
        os.execve(python, [python, "-P", "-m", "signalweave_edge.main", str(root / "edge.toml")], env)
    with (root / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        old = selected(root, "current")
        if args.action == "status":
            return {"node": node, "release": old, "previous": selected(root, "previous"), "unit": service, **probe()}
        if path.is_symlink() or path.exists() and path.read_text() != unit(node):
            raise ValueError("existing unit is not managed by this installer")
        if args.action == "rollback":
            target = selected(root, "previous")
            if not target:
                raise ValueError("no previous release")
        else:
            target = args.release
            binding = root / "broker.json"
            address = {"broker": args.broker, "port": args.port}
            if old and not binding.is_file():
                raise ValueError("missing broker binding")
            if (old or binding.exists()) and not (root / "edge.toml").is_file():
                raise ValueError("missing sensor policy, restore edge.toml before upgrading")
            if binding.exists() and json.loads(binding.read_text()) != address:
                raise ValueError("refusing to redirect an enrolled node")
            if old:
                before = json.loads((root / "releases" / old / "runtime.json").read_text())
                if any(before[key] != value for key, value in address.items()):
                    raise ValueError("refusing to redirect an enrolled node")
            material = {}
            for name, source in (("ca.crt", "ca.crt"), ("mqtt.password", node + ".password")):
                local = root / name
                if args.credentials:
                    data = (args.credentials / source).read_bytes()
                    if not data.strip() or (local.exists() and local.read_bytes() != data):
                        raise ValueError("refusing empty or changed credentials")
                    if not local.exists():
                        material[local] = data
                elif not local.is_file():
                    raise ValueError("first install requires enrollment")
            if material:
                ssl.create_default_context(cafile=str(args.credentials / "ca.crt"))
            stage(root, args)
            for local, data in material.items():
                replace(local, data)
            if not (root / "edge.toml").exists():
                # Publish the initial binding only after first-run configuration succeeds.
                python, env = runtime(root, target, node, initial_address=address)
                subprocess.run([python, "-P", "-m", "signalweave_edge.firstrun", "init", "--config",
                                str(root / "edge.toml"), "--node-id", node], env=env, cwd=root, check=True,
                               capture_output=True, timeout=45)
            if not binding.exists():
                replace(binding, json.dumps(address).encode())
        validate(root, target, node)
        if args.stage_only:
            return {"staged": target, "active": old}
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            replace(path, unit(node).encode())
        systemctl("daemon-reload")
        if old == target:
            systemctl("enable", "--now", service)
            systemctl("is-active", "--quiet", service)
            return {"node": node, "release": target, "unit": service, "active": True, **probe()}
        point(root, "current", target)
        try:
            systemctl("enable", service)
            restart(service)
        except BaseException:
            if old:
                point(root, "current", old)
                restart(service)
            else:
                (root / "current").unlink()
                systemctl("disable", "--now", service)
            raise
        if old and old != target:
            point(root, "previous", old)
        return {"node": node, "release": target, "unit": service, "active": True, **probe()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("probe", "install", "rollback", "run", "status"))
    parser.add_argument("--node")
    parser.add_argument("--release")
    parser.add_argument("--python", type=Path)
    parser.add_argument("--wheels", type=Path)
    parser.add_argument("--broker")
    parser.add_argument("--port", type=int, default=8883)
    parser.add_argument("--credentials", type=Path)
    parser.add_argument("--stage-only", action="store_true")
    args = parser.parse_args()
    if args.action != "probe" and not args.node:
        parser.error("--node required")
    os.umask(0o077)
    try:
        print(json.dumps(probe() if args.action == "probe" else install(args)))
    except (KeyError, TypeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Edge {args.action} failed ({type(exc).__name__})", file=sys.stderr)
        return 78 if args.action == "run" else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
