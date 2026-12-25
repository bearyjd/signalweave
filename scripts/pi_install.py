"""Install and look after a SignalWeave edge under the current Linux account.

`scripts/pi_deploy.py` on the workstation sends this file to the Pi and runs it there (docs/INSTALL.md). An installed
node has its own copy, for use on the Pi itself:

    cd ~/.local/share/signalweave/<node>
    python3 -I current/scripts/pi_install.py status --node <node>        # also: check, logs, sensor, rollback, remove

Exit status: 0 done, 1 not done, 3 done and running, but it does not work yet: the server has not confirmed any data, or
the device that a sensor was switched to does not answer. (78, of `run` only: settings that cannot be used.)
"""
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
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import venv
import zipfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
PARTS = ("apps/edge", "packages/event-schema", "packages/plugin-sdk", "packages/analytics",
         "adapters/gps", "adapters/environment", "adapters/sdr", "adapters/vision")
NODE = re.compile(r"[a-z][a-z0-9-]{0,40}")
RELEASE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}")
# what the edge needs from the package index, by the versions and hashes the container image uses. Debian 13 has an
# older jsonschema and Raspberry Pi OS comes without paho-mqtt.
LOCK = "infrastructure/docker/requirements-vision.txt"
NEEDS = ("attrs", "jsonschema", "jsonschema-specifications", "paho-mqtt", "referencing", "rpds-py", "typing-extensions")
VISION = ("flatbuffers", "numpy", "onnxruntime", "opencv-python-headless", "packaging", "protobuf")
MODEL = "yolox_nano.onnx"
OPTION_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")  # as in signalweave_events
OPTIONS = "apps/edge/signalweave_edge/options.py"  # a version without it ignores what was chosen
# what --offer can prepare, with the settings besides the ones that `firstrun use` has for the type
OFFERED = {"camera": ("detector=yolox", f"model=models/{MODEL}"), "gpsd": (), "sdr": (), "absent": ()}
NOT_YET = 3  # exit status: done and running, but no event is confirmed yet, or the sensor's device does not answer
STARTED = "started-with"  # the fingerprint of what the running process was started with
MADE = re.compile(r"src-[0-9a-f]{12}")  # the names that pi_deploy.py gives, after the content
TEMPORARY = re.compile(r"tmp[a-z0-9_]{8}")  # a file that `replace` had not yet given its name
RAN = "ran"  # an empty file in each version that has been active
DELIVERY_S = 60
SENSOR_S = 10
QUIET_S = 300  # a node reports about itself at least this often
MOVED = ("refusing to redirect an enrolled node: it was installed for another server address or port. If the same "
         "server moved, add --server-moved")
NO_VISION = "Install this node again with --vision (docs/INSTALL.md, Camera)"
NO_CREDENTIALS = ("this node is not on this Pi yet, and no credentials were given. Run the command on the server, "
                  "whose signalweave.env names them, with --env-file if that is elsewhere, or give the "
                  "server's secrets directory with --credentials")
RECEIVED = re.compile(r"\.unpacked\.[A-Za-z0-9]{6}")  # the directories in which pi_deploy.py receives an installation
MARK = ".signalweave-made-this"  # in those, and in a version while it is prepared: only such a directory is cleared
WAY_OUT = ("Go back to the version before with `rollback`, or install this one under another name with --release "
           "NAME. The settings of the node stay as they are")
NOT_OWN = "node directory must be private and owned by this account"
MIN_FREE_MIB = {False: 300, True: 1000}  # with the camera packages or without


class Undelivered(ValueError):
    """The node holds events that the server has not confirmed."""


class BadConfig(ValueError):
    """The node would not start. The reason may repeat a part of edge.toml, such as a camera's address with its
    password, so it goes to the person at the terminal and never to the log."""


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
    cfg = record(directory)
    if cfg is None:
        raise ValueError(f"the installed version {release} was changed or damaged. {WAY_OUT}")
    binding = initial_address or json.loads((root / "broker.json").read_text())
    if binding != {"broker": cfg["broker"], "port": cfg["port"]}:
        raise ValueError("release broker differs from enrollment")
    if cfg["source"] != source_digest(directory, source_files(directory)):
        raise ValueError(f"the installed version {release} was changed or damaged. {WAY_OUT}")
    python = cfg["python"]
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "USER", "XDG_RUNTIME_DIR")}
    env.update(PYTHONPATH=os.pathsep.join(str(directory / p) for p in PARTS), PYTHONNOUSERSITE="1",
               PYTHONDONTWRITEBYTECODE="1", SW_MQTT_HOST=cfg["broker"], SW_MQTT_PORT=str(cfg["port"]),
               SW_NODE_ID=node, SW_MQTT_USER=node, SW_MQTT_PASSWORD_FILE=str(root / "mqtt.password"),
               SW_MQTT_CAFILE=str(root / "ca.crt"), SW_SPOOL_PATH=str(root / "spool.db"))
    if (root / "command.key").is_file():  # the dashboard may change this node's settings (--remote-settings)
        env.update(SW_COMMAND_KEY_FILE=str(root / "command.key"), SW_REMOTE_STATE=str(root / "remote.json"))
    return python, env


def validate(root, release, node, *, sensors=True):
    """Whether the node would start and, with `sensors`, each of them can be made. A node that starts does not ask for
    the second: there a sensor that cannot be made fails alone."""
    python, env = runtime(root, release, node)
    ssl.create_default_context(cafile=env["SW_MQTT_CAFILE"])
    if not (root / "mqtt.password").read_bytes().strip():
        raise ValueError("empty node password")
    code = """
import sys, traceback
def broken():
    traceback.print_exc()
    sys.exit(3)
try:
    import jsonschema, paho.mqtt.client
    from signalweave_edge.config import load, build_adapters
    from signalweave_edge.main import main
except Exception:
    broken()
cfg = load(sys.argv[1], {})
if cfg.node_id != sys.argv[2] or cfg.clock != 'real' or cfg.profile != 'production':
    raise ValueError('node identity, real clock and production privacy are required')
if sys.argv[3] == 'sensors':
    build_adapters(cfg)
"""
    own_python = Path(python).is_relative_to(root / "releases" / release)
    try:
        done = child([python, "-P", "-c", code, str(root / "edge.toml"), node,
                               "sensors" if sensors else "-"], cwd=root, env=env,
                              capture_output=True, text=True, timeout=90)
    except OSError as exc:
        raise ValueError(f"the Python of the installed version {release} cannot be started ({exc.strerror}). "
                         f"{WAY_OUT}") from None
    if done.returncode:
        why = (done.stderr.strip().splitlines() or ["no reason given"])[-1]
        missing = re.search(r"No module named '([A-Za-z0-9_.]+)'", why)
        if own_python and done.returncode == 3:
            raise ValueError(f"the packages of the installed version {release} do not load: {why[:300]}. {WAY_OUT}")
        if own_python and missing:
            raise ValueError(f"a sensor needs the Python package {missing[1]}, which is not on this machine. "
                             + (NO_VISION if missing[1] == "cv2" else "It comes with the system's packages for that "
                                "sensor (docs/INSTALL.md)"))
        if missing:
            raise ValueError(f"the Python environment lacks {missing[1]}. Leave out --python to have one made")
        raise BadConfig(f"the node would not start with this edge.toml: {why[:300]}")


def offers(args):
    """--offer cam=camera,wx=absent: [(sensor, type)]. Prepared for the dashboard to choose by name (ADR-0031)."""
    wanted = [tuple(item.partition("=")[::2]) for given in args.offer or [] for item in given.split(",")]
    for sensor, kind in wanted:
        if not NODE.fullmatch(sensor) or kind not in OFFERED:
            raise ValueError(f"--offer takes <sensor>=<type>, for example cam=camera; types: {', '.join(OFFERED)}")
    return wanted


def check_settings(args):
    if offers(args):
        if args.stage_only:
            raise ValueError("--offer cannot be combined with --stage-only")
        have = Path.home() / ".local/share/signalweave" / args.node / "command.key"
        sent = args.credentials and args.credentials / f"{args.node}.key"
        if not have.is_file() and not (sent and sent.is_file()):
            raise ValueError("--offer needs --remote-settings: without it the dashboard can choose nothing")
        if any(kind == "camera" for _, kind in offers(args)) and not args.vision:
            raise ValueError("--offer of a camera needs --vision")
    if not args.release or not RELEASE.fullmatch(args.release):
        raise ValueError("supply a release name")
    if not args.broker or not re.fullmatch(r"[A-Za-z0-9.:_-]{1,253}", args.broker) or not 1 <= args.port <= 65535:
        raise ValueError("a broker and valid TLS port are required")


def locked(text, names):
    """The blocks of a hash-pinned requirements file for `names`, which all have to be in it."""
    blocks = dict(re.findall(r"(?m)^([a-z0-9][a-z0-9._-]*)==((?:[^\n]*\\\n)*[^\n]*)", text))
    missing = [n for n in names if n not in blocks]
    if missing:
        raise ValueError("the list of packages lacks " + ", ".join(missing))
    return "".join(f"{n}=={blocks[n]}\n" for n in names)


def names(vision):
    """The packages of a node, with those for a camera or without."""
    return NEEDS + (VISION if vision else ())


def packages(args):
    """What this release installs, from the package index or from --wheels, as text for its record; None with an own
    interpreter."""
    return None if args.python else locked((SOURCE / LOCK).read_text(), names(args.vision))


def processor():
    """As in the names of packages. A 32-bit system can run on a 64-bit kernel, whose name says nothing then."""
    return platform.machine() if sys.maxsize > 2**32 else f"32-bit-{platform.machine()}"


def glibc():
    """The n of glibc 2.n, which the names of packages ask for; -1 with another C library."""
    try:
        said = re.fullmatch(r"glibc 2\.([0-9]+)(\..*)?", os.confstr("CS_GNU_LIBC_VERSION") or "")
    except (OSError, ValueError):
        said = None
    return int(said[1]) if said else -1


def file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fits(wheel, machine, python, libc):
    """Whether pip takes a file of this name on Linux with this processor, Python, such as "3.13", and glibc 2.`libc`.
    Of the unusual names it refuses some that pip would take, and never the other way."""
    parts = wheel.removesuffix(".whl").split("-")
    if len(parts) != 5:
        return False
    tags, abis, places = (set(part.split(".")) for part in parts[2:])
    minor = int(python.partition(".")[2])
    own = f"cp3{minor}"
    pure = "py3" in tags and "none" in abis
    if pure and "any" in places:
        return True
    needs = [17 if place == f"manylinux2014_{machine}" else int(said[1]) for place in places
             if (said := re.fullmatch(rf"manylinux(?:2014|_2_([0-9]+))_{re.escape(machine)}", place))]
    built = own in tags and own in abis or "abi3" in abis and tags & {f"cp3{n}" for n in range(2, minor + 1)}
    return bool(pure or built) and min(needs, default=99) <= libc


def honest(path):
    """Whether a package was built for what its file name says: pip goes by the name, and the hashes that the list has
    for one package are those of all its files."""
    name, version, *parts = path.name.removesuffix(".whl").split("-")
    try:
        with zipfile.ZipFile(path) as z:
            text = z.read(f"{name}-{version}.dist-info/WHEEL").decode()
    except (KeyError, ValueError, zipfile.BadZipFile):
        return False
    tags, abis, places = (part.split(".") for part in parts)
    return {line[4:].strip() for line in text.splitlines() if line.startswith("Tag:")} == {
        f"{tag}-{abi}-{place}" for tag in tags for abi in abis for place in places}


def select(files, text, wanted, machine, python, libc):
    """Of `files`, {path: SHA-256}, one for each wanted package: with the version and a hash that the list in `text`
    has, for this processor, Python and C library. Returns the files, and the packages without one."""
    found, missing = [], []
    for name in wanted:
        block = locked(text, (name,))
        version = re.match(r"[^=]+==([^\s;\\]+)", block)[1]
        hashes = set(re.findall(r"--hash=sha256:([0-9a-f]{64})", block))
        good = sorted(f for f, digest in files.items() if digest in hashes and fits(f.name, machine, python, libc)
                      and [re.sub(r"[-_.]+", "-", f.name.split("-")[0]).lower(), f.name.split("-")[1]]
                      == [name, version] and honest(f))
        if good:
            found.append(good[0])
        else:
            missing.append(f"{name} {version}")
    return found, missing


def from_folder(args):
    """This machine in words, the files of the directory --wheels to install on it, {path: SHA-256}, and what to say if
    some are missing."""
    files = {path: file_hash(path) for path in args.wheels.glob("*.whl") if path.is_file()}
    here = "{}.{}".format(*sys.version_info[:2])
    found, missing = select(files, (SOURCE / LOCK).read_text(), names(args.vision), processor(), here, glibc())
    why = ("no file with the listed version and hash, under its own name, for: "
           + ", ".join(missing) + ". Make the folder anew with scripts/offline_bundle.py (docs/INSTALL.md, A Pi "
           "without internet)")
    return f"Python {here} on {processor()}", {path: files[path] for path in found}, why if missing else ""


HELD = []  # the lock of the node that is worked on
# What venv.create(with_pip=True) runs, but pip, which this starts in turn, gets the lock too
ENSURE = """import functools, runpy, subprocess
subprocess.Popen = functools.partial(subprocess.Popen, close_fds=False)
runpy.run_module('ensurepip', run_name='__main__', alter_sys=True)
"""


def child(command, **how):
    """subprocess.run, for a program that holds the node's lock as well: if this one is killed, nobody deletes or
    changes what the other is still writing."""
    return subprocess.run(command, pass_fds=HELD, **how)


def environment(python, where):
    """An environment that also sees the system's packages, with a pip of its own: made while it does not see them, for
    ensurepip would find the system's pip enough."""
    venv.create(where)
    child([python, "-I", "-c", ENSURE, "--upgrade", "--default-pip"], check=True, capture_output=True)
    venv.create(where, system_site_packages=True)


def shut_off():
    """The environment for a pip that must reach nothing: no setting of this machine, from a variable or a pip.conf,
    can add a place to look at. --no-index alone leaves those of find-links."""
    kept = {k: v for k, v in os.environ.items()
            if not k.lower().startswith("pip_") and not k.lower().endswith("_proxy")}
    return kept | {"PIP_CONFIG_FILE": os.devnull}  # pip then reads no file at all


def fill(python, dest, wanted, wheels=None):
    """Install the pinned packages into the release's own environment: from the package index, or exactly the files
    `wheels`, {path: SHA-256}. pip never sees the directory they are in, where it could take another by its name. The
    hashes are asked for either way. An index or proxy that is set on this machine counts only online."""
    listing = dest / "requirements.txt"
    listing.write_text(wanted)
    if wheels:
        listing = dest / "wheels.txt"
        listing.write_text("".join(f"{path.name.split('-')[0]} @ {path.absolute().as_uri()} --hash=sha256:{digest}\n"
                                   for path, digest in wheels.items()))
    source = ["--isolated", "--no-index"] if wheels else []
    done = child([python, "-m", "pip", "install", "--quiet", "--no-input", "--disable-pip-version-check",
                           "--only-binary=:all:", "--require-hashes", *source, "-r", str(listing)],
                          capture_output=True, text=True, timeout=1800, env=shut_off() if wheels else None)
    if done.returncode:
        said = [line for line in done.stderr.splitlines() if line.startswith("ERROR:")]
        why = ("They came from the folder given" if wheels else
               "The Pi needs internet access for this step, or use --bundle")
        raise ValueError(f"the Python packages could not be installed. {why} (docs/INSTALL.md, A Pi without internet). "
                         "pip said: " + (said or ["nothing"])[-1][:300])


def unusable(python, vision):
    """Why the installed packages do not work on this machine; empty if they do."""
    modules = ["jsonschema", "paho.mqtt.client"] + ["cv2", "numpy", "onnxruntime"] * vision
    try:
        done = child([python, "-I", "-c", "import " + ", ".join(modules)], capture_output=True, text=True,
                              timeout=180)
    except (OSError, subprocess.SubprocessError) as exc:
        return type(exc).__name__
    return "" if not done.returncode else (done.stderr.strip().splitlines() or [f"status {done.returncode}"])[-1][:300]


def ours(path):
    """Whether this is a directory that this program made for a while: a real one of this account, with the mark."""
    try:
        state = os.lstat(path)
        return stat.S_ISDIR(state.st_mode) and state.st_uid == os.getuid() and stat.S_ISREG(
            os.lstat(path / MARK).st_mode)
    except OSError:
        return False


def discard(path):
    """Delete such a directory: first it is marked and no version any more, and the mark goes last. So what a cut leaves
    of it can still be told from anything else, and is not taken for whole."""
    with contextlib.suppress(OSError):  # on a full disk
        (path / MARK).touch()
    (path / "runtime.json").unlink(missing_ok=True)
    for inside in path.iterdir():
        if inside.name != MARK:
            shutil.rmtree(inside) if inside.is_dir() and not inside.is_symlink() else inside.unlink()
    (path / MARK).unlink(missing_ok=True)
    path.rmdir()


@contextlib.contextmanager
def alone(path):
    """True inside if nobody else holds the lock of this file or directory, which is held then."""
    held = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(held)


def unfinished(root):
    """Versions whose preparation was cut off: runtime.json is written last. An active one is damaged instead."""
    if (root / "releases").is_symlink():
        return []
    kept = {selected(root, "current"), selected(root, "previous")}
    return [path for path in (root / "releases").glob("*") if RELEASE.fullmatch(path.name) and path.name not in kept
            and ours(path) and not (path / "runtime.json").exists()]


@contextlib.contextmanager
def leftovers(root):
    """What installations that were cut off left and the next one clears: `clear` deletes it, `room` counts it. None if
    another one is at work: it holds install.lock, as does each program that it started, also if it is killed itself.
    One that still receives holds a lock on its own directory."""
    lock = root / "install.lock"
    if lock.is_symlink():
        yield None
        return
    with alone(lock) if lock.exists() else contextlib.nullcontext() as free:
        yield None if free is False else [path for path in sorted(root.glob(".unpacked.*")) if RECEIVED.fullmatch(
            path.name) and ours(path)] + (unfinished(root) if free else [])


def own(root):
    """Whether this is a node's directory that may be worked in."""
    return root.is_dir() and not root.is_symlink() and root.stat().st_uid == os.getuid() and not (
        root.stat().st_mode & 0o077)


def clear(root):
    """Before an installation is sent, so that the room it was promised is there. Refuses if another one is at work."""
    if not os.path.lexists(root):
        return
    if not own(root):
        raise ValueError(NOT_OWN)
    if (root / "install.lock").is_symlink():
        raise ValueError("linked enrollment file")
    with leftovers(root) as left:
        if left is None:
            raise BlockingIOError
        for path in left:
            with contextlib.suppress(FileNotFoundError), alone(path) as free:
                if free:
                    discard(path)


def room(root):
    """The free space in MiB, with what `clear` makes free before anything is received."""
    size = 0
    with leftovers(root) if own(root) else contextlib.nullcontext() as left:
        for path in left or []:
            with contextlib.suppress(FileNotFoundError), alone(path) as free:
                for at, _, inside in os.walk(path) if free else ():
                    for name in inside:
                        with contextlib.suppress(FileNotFoundError):  # it is being deleted
                            file = os.lstat(os.path.join(at, name))
                            size += file.st_blocks * 512 * (file.st_nlink == 1)  # else it stays under its other name
    there = next(path for path in (root, *root.parents) if path.exists())  # it can be on another disk than the home
    return (shutil.disk_usage(there).free + size) // 2**20


def record(release):
    """What was written down when this version was made, or None if that is damaged: another can still replace it."""
    try:
        cfg = json.loads((release / "runtime.json").read_text())
        return cfg if {"broker", "port", "python", "source"} <= cfg.keys() else None
    except (OSError, ValueError, AttributeError):
        return None


def make_way(release):
    """Delete what is in the way of the version that is wanted, if it is provably what `stage` made: it has the mark,
    or, as before there was one, the installer's own copy and beside it nothing but what `stage` makes. Else refuse."""
    inside = {path.name for path in release.iterdir()}
    made = {"scripts", "venv", "requirements.txt", "wheels.txt", "runtime.json", *(p.split("/")[0] for p in PARTS)}
    copy = release / "scripts/pi_install.py"

    def unread(error):
        raise error  # what cannot be looked at is not empty
    begun = any(files or any(os.path.islink(os.path.join(at, name)) for name in below)
                for at, below, files in os.walk(release, onerror=unread))  # else nothing is lost
    if begun and not ours(release) and (
            copy.parent.is_symlink() or copy.is_symlink() or not copy.is_file()
            or any(name not in made and not (TEMPORARY.fullmatch(name) and (release / name).is_file())
                   for name in inside)):
        raise ValueError(f"{release} is there, and nothing shows that this program made it. Move it away, or give "
                         "another name with --release")
    discard(release)


def stage(root, args):
    """Prepare the version, if it is not there. Whether it was made now."""
    dest = root / "releases" / args.release
    if dest.is_symlink() or dest.parent.is_symlink():
        raise ValueError("expected a local release directory")
    files = list(source_files())
    python = str(args.python.absolute()) if args.python else str(dest / "venv/bin/python")
    cfg = {"broker": args.broker, "port": args.port, "python": python, "source": source_digest(SOURCE, files)}
    wanted = packages(args)
    if wanted:
        cfg["packages"] = hashlib.sha256(wanted.encode()).hexdigest()
    known, active = record(dest), args.release in (selected(root, "current"), selected(root, "previous"))
    if dest.exists() and known is None and active:
        raise ValueError(f"the installed version {args.release} was changed or damaged. {WAY_OUT}")
    ran = active or (dest / RAN).exists()
    if dest.is_dir() and not (dest / "runtime.json").exists():
        make_way(dest)  # a preparation that was cut off: that file is written last
    whole = known is not None and all(there.is_file() and there.read_bytes() == path.read_bytes() for path in files
                                      for there in [dest / path.relative_to(SOURCE)])
    # as a power cut soon after can leave it. A version of other content or settings is not damaged, and is told of
    # below, as is one with a name that a person chose
    if dest.exists() and not whole and not ran and (
            ours(dest) or MADE.fullmatch(args.release)) and known in (None, cfg):
        make_way(dest)
    if dest.exists():
        if known != cfg:
            raise ValueError(f"release already exists with different content or settings. {WAY_OUT}")
        if not whole:
            raise ValueError(f"the installed source differs. {WAY_OUT}")
        if ran or args.python or not unusable(python, args.vision):
            if ours(dest):
                (dest / MARK).unlink()  # cut off in the very last step
            return False
    found = {}
    if args.wheels and not args.python:
        _, found, why = from_folder(args)
        if why:  # also with --no-check: pip gets nothing that was not looked at
            raise ValueError(why)
    if dest.exists():
        make_way(dest)  # nothing ever ran from it, and nothing would
    dest.mkdir(parents=True)
    try:
        (dest / MARK).touch()
        for path in files:
            target = dest / path.relative_to(SOURCE)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        if not args.python:
            try:
                environment(python, dest / "venv")
            except subprocess.CalledProcessError:
                raise ValueError("the version's own Python environment could not be made. Is python3-venv installed on "
                                 "this machine?") from None
            fill(python, dest, wanted, found)
            if why := unusable(python, args.vision):
                raise ValueError(f"the packages do not work on this machine, and were taken away again: {why}")
        os.sync()  # what this file vouches for has to outlast a power cut if the file does
        replace(dest / "runtime.json", json.dumps(cfg).encode())
        (dest / MARK).unlink()
        return True
    except BaseException:
        discard(dest)
        raise


def systemctl(*args):
    child(["systemctl", "--user", *args], check=True, timeout=60)


def quiet(*command, timeout=20):
    """(exit status, standard output) of a command that only reads; a missing program is status 127."""
    try:
        done = child(command, capture_output=True, text=True, timeout=timeout)
        return done.returncode, done.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return 127, ""


def broker_problem(broker, port, cafile):
    """Why this machine cannot use the broker, or None: name, connection and certificate; it does not sign in."""
    try:
        context = ssl.create_default_context(cafile=str(cafile))
        with socket.create_connection((broker, port), timeout=8) as raw, \
                context.wrap_socket(raw, server_hostname=broker):
            return None
    except socket.gaierror:
        return f"this machine cannot find {broker}. Use the server's IP address, or a name your router knows"
    except ssl.SSLCertVerificationError as exc:
        if "expired" in str(exc) or "not yet valid" in str(exc):
            return "the server's certificate is not valid at this time. Check the clock on both machines"
        if "mismatch" in str(exc) or "doesn't match" in str(exc):
            return (f"the server's certificate is not made out for {broker}. On the server run "
                    f"python3 scripts/signalweave_init.py --host {broker} --reissue-certs")
        return "the server's certificate does not belong to this ca.crt. Copy the current one from the server"
    except ConnectionRefusedError:
        return f"nothing answers at {broker} port {port}. Is the server running, and is the port right?"
    except OSError:
        return f"no connection to {broker} port {port}. Check the address, the network and the server's firewall"


def check(args, cafile=None):
    """What an installation needs, as (state, text, what to do): "ok", "warn" or "stop". Changes nothing."""
    out = []

    def item(good, text, do="", otherwise="stop"):
        out.append(("ok" if good else otherwise, text, "" if good else do))
    item(sys.version_info >= (3, 11), f"Python {platform.python_version()}", "Python 3.11 or later is needed: use "
         "Raspberry Pi OS of 2023 (Bookworm) or later")
    if args.vision and not args.python:
        item(sys.version_info >= (3, 12), "Python for the camera packages", "they need Python 3.12 or later, which is "
             "in Raspberry Pi OS of 2025 (Trixie). Without --vision this Pi can be a node for the other sensors")
    item(quiet("systemctl", "--user", "show-environment")[0] == 0, "service manager for this account",
         "sign in over SSH as the account itself, not through su or sudo")
    if not args.python:
        try:
            import ensurepip  # noqa: F401
            has = True
        except ImportError:
            has = False
        item(has, "Python virtual environments", "run: sudo apt install python3-venv")
    if args.wheels and not args.python:
        here, _, why = from_folder(args)
        item(not why, f"packages without internet, for {here}", why)
    root = Path.home() / ".local/share/signalweave" / args.node
    if args.node != "check":  # that stands for no node
        item(args.credentials or enrolled(root), "credentials for this node", NO_CREDENTIALS)
    free, need = room(root), MIN_FREE_MIB[bool(args.vision)]
    item(free >= need, f"{free} MiB free", f"free at least {need} MiB")
    item(probe()["linger"], "starts by itself after a reboot", "run on the Pi: sudo loginctl enable-linger "
         + pwd.getpwuid(os.getuid()).pw_name, "warn")
    synced = quiet("timedatectl", "show", "-p", "NTPSynchronized", "--value")[1]
    item(synced != "no", "clock is set from the network", "the clock is not synchronised yet: events would carry a "
         "wrong time. Look at: timedatectl", "warn")
    if args.broker and cafile:
        why = broker_problem(args.broker, args.port, cafile)
        # only preparing a version needs no server
        item(why is None, f"server {args.broker} port {args.port}", why, "warn" if args.stage_only else "stop")
    return out


def shown(items):
    mark = {"ok": "  ok    ", "warn": "  note  ", "stop": "  STOP  "}
    return "\n".join(mark[state] + text + (f": {do}" if do else "") for state, text, do in items)


def waiting_events(root):
    """How many events of the node's queue the server has not confirmed."""
    path = root / "spool.db"
    if not path.is_file():
        return 0
    with contextlib.closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=10)) as db:
        return db.execute("SELECT COUNT(*) FROM spool WHERE sent=0").fetchone()[0]


def last_confirmed(root):
    """Seconds since the newest event that the server confirmed was sent; None if there is none."""
    with contextlib.suppress(sqlite3.Error, OSError, TypeError, ValueError), \
            contextlib.closing(sqlite3.connect(f"{(root / 'spool.db').as_uri()}?mode=ro", uri=True, timeout=10)) as db:
        sent = db.execute("SELECT MAX(published_at) FROM spool WHERE sent=1").fetchone()[0]
        return max(0, round(time.time() - float(sent)))


def log_lines(service, lines, since=None):
    """The node's log. `journalctl --user` shows nothing on Raspberry Pi OS, whose journal is kept in memory."""
    when = ["--since", f"@{since:.6f}"] if since else []
    return quiet("journalctl", f"_SYSTEMD_USER_UNIT={service}", "-o", "cat", "--no-pager", "-n", str(lines), *when)[1]


def troubles(service, lines, since=None):
    """The warnings and errors among the last lines of the log."""
    return [line for line in log_lines(service, lines, since).splitlines()
            if " WARNING " in line or " ERROR " in line or line.startswith("Edge run failed")]


def prune(root):
    """Delete versions that ran before the previous one: with the camera packages each takes 250 MB. One that was
    prepared and never ran has no mark, and stays."""
    keep = {selected(root, "current"), selected(root, "previous")}
    for old in (root / "releases").iterdir():
        if old.name not in keep and RELEASE.fullmatch(old.name) and not old.is_symlink() and (old / RAN).is_file():
            discard(old)


def started_at(service):
    """When the running process was started, in seconds since 1970; None if it does not run or systemd does not say."""
    said = quiet("systemctl", "--user", "show", "-p", "ExecMainStartTimestamp", "--value", "--timestamp=unix",
                 service)[1]
    return float(said[1:]) if re.fullmatch(r"@[0-9]+", said) else None


def last_start(root, service):
    """The same to a fraction of a second, if this version's `run` made its mark just before the edge began: so that
    what the process before it said in the same second is not taken for this one's."""
    began = started_at(service)
    with contextlib.suppress(OSError):
        return began and max(began, (root / STARTED).stat().st_mtime)
    return began


def fingerprint(root):
    """Of the active version and everything else that the node reads at its start."""
    parts = [str(selected(root, "current")).encode()]
    for name in ("edge.toml", "broker.json", "ca.crt", "mqtt.password", "command.key"):
        parts.append((root / name).read_bytes() if (root / name).is_file() else b"")
    return hashlib.sha256(b"".join(hashlib.sha256(part).digest() for part in parts)).hexdigest()


def outdated(root):
    """Whether the process was started with something else than what is there now, as after a command that was cut off.
    `run` keeps the mark; a version from before that keeps none, and is started once more."""
    try:
        return (root / STARTED).read_bytes() != fingerprint(root).encode()
    except OSError:
        return True


def confirmed_since(root, since):
    """Whether the server said that it has an event that was sent after `since`. A refused event is finished too, but
    proves nothing; versions before 2026-12 kept no outcome."""
    with contextlib.closing(sqlite3.connect(f"{(root / 'spool.db').as_uri()}?mode=ro", uri=True, timeout=10)) as db:
        return db.execute("SELECT 1 FROM spool WHERE sent=1 AND published_at>=? AND COALESCE(outcome, 'accepted') IN "
                          "('accepted', 'duplicate') LIMIT 1", (since,)).fetchone() is not None


def delivered(root, service, since, wait=DELIVERY_S):
    """Wait until the server has confirmed an event sent after `since`. None, or what is known about why not."""
    due = time.monotonic() + wait
    while time.monotonic() < due:
        with contextlib.suppress(sqlite3.Error):
            if confirmed_since(root, since):
                return None
        time.sleep(2)
    said = troubles(service, 50, since)
    return said[-1].split(" ", 2)[-1] if said else "the log says nothing about it"


def configured(root):
    """The sensors in edge.toml, as far as it can be read."""
    with contextlib.suppress(OSError, ValueError):
        import tomllib
        found = tomllib.loads((root / "edge.toml").read_text()).get("adapter", [])
        return [{"id": a.get("id"), "type": a.get("type")} for a in found if isinstance(a, dict)] \
            if isinstance(found, list) else []
    return []


def prepared(root):
    """The [[option]] blocks of edge.toml, as far as they can be read: only names and types, and none that is no
    label, because it can be anything."""
    with contextlib.suppress(OSError, ValueError):
        import tomllib
        found = tomllib.loads((root / "edge.toml").read_text()).get("option", [])
        return [{key: o.get(key) for key in ("sensor", "name", "type")} for o in found if isinstance(o, dict)
                and all(isinstance(v, str) and OPTION_NAME.fullmatch(v)
                        for v in (o.get("sensor"), o.get("name"), o.get("type", "absent")))] \
            if isinstance(found, list) else []
    return []


def chosen(root, release):
    """What was chosen in the dashboard, by sensor, if this version knows about it."""
    with contextlib.suppress(OSError, ValueError, AttributeError, KeyError, TypeError):
        if (root / "releases" / release / OPTIONS).is_file():
            said = json.loads((root / "remote.json").read_text()).get("options", {})
            return {sensor: choice["name"] + (" (given up: the node kept crashing)" if choice["state"] == "fallback"
                                              else "") for sensor, choice in said.items()
                    if OPTION_NAME.fullmatch(choice["name"])}
    return {}


def offer(root, release, node, wanted):
    """Prepare the choices that are not there yet. One that is there was perhaps edited, and stays as it is."""
    python, env = runtime(root, release, node)
    there = {(o["sensor"], o["name"]) for o in prepared(root)}
    for sensor, kind in wanted:
        if (sensor, kind) not in there:
            command = ["offer", sensor, kind, "--config", str(root / "edge.toml")]
            for setting in OFFERED[kind]:
                command += ["--set", setting]
            done = child([python, "-P", "-m", "signalweave_edge.firstrun", *command], env=env, cwd=root,
                                  capture_output=True, text=True, timeout=60)
            if done.returncode:
                why = (done.stderr.strip().splitlines() or ["it was refused"])[-1].removeprefix("error: ")
                raise ValueError(f"--offer {sensor}={kind}: {why}")


def takes_commands(root, release):
    """Whether the active version hands the key to the edge: a version from before --remote-settings does not."""
    with contextlib.suppress(OSError, TypeError):
        return (root / "command.key").is_file() and "SW_COMMAND_KEY_FILE" in (
            root / "releases" / release / "scripts/pi_install.py").read_text()
    return False


def status(root, node, service):
    current, waiting = selected(root, "current"), None
    with contextlib.suppress(sqlite3.Error):
        waiting = waiting_events(root)
    problem = None
    running = quiet("systemctl", "--user", "is-active", service)[1] == "active"
    began = last_start(root, service) if running else None
    lines = troubles(service, 200, began)  # of a running node only what this process said
    if current and not running:
        try:
            validate(root, current, node)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            problem = reason(exc)
    return {"node": node, "release": current, "previous": selected(root, "previous"), "unit": service,
            "running": running, "problem": problem,
            "since": quiet("systemctl", "--user", "show", "-p", "ActiveEnterTimestamp", "--value", service)[1],
            "waiting": waiting, "confirmed_s_ago": last_confirmed(root), "sensors": configured(root),
            "offers": prepared(root), "chosen": chosen(root, current),
            "remote_settings": takes_commands(root, current),
            "damaged_spools": len(list(root.glob("spool.db.damaged-*"))), "last_warning": lines[-1] if lines else None,
            "warning_since_start": bool(lines and began),
            **probe()}


def ago(seconds):
    for unit, size in (("days", 86400), ("hours", 3600), ("minutes", 60)):
        if seconds >= 2 * size:
            return f"{seconds // size} {unit} ago"
    return f"{seconds} seconds ago"


def describe(s):
    """`status` for a person."""
    rows = [("node", s["node"]), ("version", f"{s['release'] or 'none active'}"
                                  + (f" (before it: {s['previous']})" if s["previous"] else "")),
            ("running", f"yes, since {s['since']}" if s["running"] else "NO"),
            ("after a reboot", "starts by itself" if s["linger"] else "starts only once this account signs in"),
            ("events", "the queue cannot be read" if s["waiting"] is None else f"{s['waiting']} waiting for the server"
             + ("" if (age := s["confirmed_s_ago"]) is None else f"; the last confirmed one was sent {ago(age)}")),
            ("settings", "can be changed from the dashboard" if s["remote_settings"] else "only on this machine")]
    rows += [("sensor", f"{a['id']}: {a['type']}" + (" (simulated)" if str(a["type"]).startswith("sim-") else ""))
             for a in s["sensors"]]
    rows += [("may be chosen", f"{o['sensor']}: {o['name']} ({o['type'] or 'no sensor'})") for o in s["offers"]]
    rows += [("chosen", f"{sensor.removeprefix(s['node'] + '-')}: {name}, in the dashboard")
             for sensor, name in sorted(s["chosen"].items())]
    if s["problem"]:
        rows.insert(3, ("because", s["problem"]))
    if s["damaged_spools"]:
        rows.append(("set aside", f"{s['damaged_spools']} damaged queue files, see docs/PRIVACY.md"))
    if s["last_warning"]:
        older = s["running"] and not s["warning_since_start"]  # systemd did not say when the node was started
        rows.append(("last warning", s["last_warning"] + (" (perhaps from before the present start)" if older else "")))
    return "\n".join(f"  {name:<16}{value}" for name, value in rows)


def change_sensor(root, node, service, words, settings):
    """List the sensors, or switch or remove one with the node's own `firstrun`, and start the node with the result.
    Returns what happened, and False if the node says that the new device does not work."""
    current = selected(root, "current")
    if not current:
        raise ValueError("no active release")
    if words != ["list"] and (words[:1], len(words)) not in ((["use"], 3), (["remove"], 2), (["offer"], 3),
                                                              (["offer"], 4), (["withdraw"], 3)):
        raise ValueError("say: sensor list, sensor use <id> <type> [--set key=value], sensor remove <id>, "
                         "sensor offer <id> <type> [name] [--set key=value], or sensor withdraw <id> <name>")
    if words[0] in ("offer", "withdraw") and not (root / "releases" / current / OPTIONS).is_file():
        raise ValueError("the active version cannot do this yet. Update the node first")
    python, env = runtime(root, current, node)
    config = root / "edge.toml"
    if words[0] in ("use", "offer") and words[2] == "camera" and child(
            [python, "-P", "-c", "import cv2"], env=env, cwd=root, capture_output=True, timeout=60).returncode:
        raise ValueError(f"the camera packages are missing. {NO_VISION}")
    command = ["status" if words == ["list"] else words[0], *words[1:], "--config", str(config)]
    for given in settings or []:
        command += ["--set", given]

    def firstrun():  # by standard input: a setting can be a camera's address with its password
        done = child([python, "-P", "-c", "import json, sys; from signalweave_edge.firstrun import main; "
                               "sys.exit(main(json.load(sys.stdin)))"], input=json.dumps(command), env=env, cwd=root,
                              capture_output=True, text=True, timeout=60)
        if done.returncode:
            why = (done.stderr.strip().splitlines() or ["the change was refused"])[-1]
            raise ValueError(why.removeprefix("error: "))
        return done.stdout.rstrip()
    if words == ["list"]:
        return firstrun(), True
    before, since, tried, told = config.read_bytes(), time.time(), False, ""
    try:
        try:
            told = firstrun()
        except ValueError as exc:
            if not outdated(root):
                raise
            # perhaps an earlier change that was cut off before its restart. Said, not guessed at
            raise ValueError(f"{exc}. Also, the node has not read its newest settings yet. To check and apply them, "
                             "run the install command again") from None
        validate(root, current, node)
        tried = True
        restart(service)
    except BaseException:
        if config.read_bytes() != before:
            replace(config, before)
        if tried:
            restart(service)
        raise
    if words[0] == "remove":
        return f"{words[1]} is removed. The node runs again without it.", True
    if words[0] == "withdraw":
        return f"That choice is no longer offered for {words[1]}. The node runs again.", True
    if words[0] == "offer":
        return (f"{(words[3:] or words[2:])[0]} can be chosen for {words[1]} now, and the node runs again as before. "
                + ("Choose it in the dashboard: Admin, What a sensor is." if (root / "command.key").is_file() else
                   "But this node takes no settings from the dashboard: install it with --remote-settings.")), True
    # after its first line, which asks for a restart, `use` says whether a GPS sends where it is
    more = "".join(f"\n  {line}" for line in told.splitlines()[1:])
    time.sleep(SENSOR_S)  # a device that is not there is noticed when it is first used
    said = troubles(service, 50, last_start(root, service) or since)
    ours = re.compile(rf" adapter {node}-{re.escape(words[1])} (?:failed|did not start): ")  # as edge/node.py says it
    against = [line for line in said if ours.search(line)]
    if against:
        return (f"{words[1]} is switched to {words[2]} and the node runs again, but this sensor does not work yet. The "
                f"node keeps trying, and the other sensors go on.\n  The log says: {against[-1]}{more}"), False
    return (f"{words[1]} is switched to {words[2]} and the node runs again. In the first {SENSOR_S} seconds it "
            "reported no fault of this sensor. Whether data arrives shows on the dashboard, under Admin, Sensors and "
            "their adapters."
            + more
            + (f"\n  The log also says: {said[-1]}" if said else "")), True


def remove(root, service, path, discard):
    """Stop the node and delete what the installer made. Refuses while events are waiting, unless `discard`, and while
    another installation is received."""
    for place in root.glob(".unpacked.*"):
        if RECEIVED.fullmatch(place.name) and place.is_dir() and not place.is_symlink():
            with alone(place) as free:
                if not free:
                    raise BlockingIOError
    ran = quiet("systemctl", "--user", "is-active", service)[1] == "active"

    def damaged():  # looked at each time: a start can set the queue aside
        return len(list(root.glob("spool.db.damaged-*")))

    def left():
        aside = damaged()
        try:
            waiting = waiting_events(root)
        except sqlite3.Error:
            waiting = "an unknown number of"
        kept = f" and {aside} damaged queue files are kept" if aside else ""
        return "" if not waiting and not aside else f"{waiting} events are not confirmed by the server{kept}"

    def start():  # so that it can deliver them
        if path.exists():
            with contextlib.suppress(subprocess.CalledProcessError):
                systemctl("start", service)
    if not discard and not ran and not damaged() and left():
        start()
    for _ in range(5):  # a running node often has an event or two on their way
        if discard or not left():
            break
        time.sleep(2)
    if not discard:
        why = left()
        if not why and path.exists():
            systemctl("stop", service)  # only now nothing can be added any more
            why = left()
            if why and (ran or not damaged()):
                start()
        if why:
            raise Undelivered(f"{why}. Bring the server back and try again, or add --discard to delete them")
    if path.exists():
        systemctl("disable", "--now", service)
        path.unlink()
        systemctl("daemon-reload")
    shutil.rmtree(root)


def reason(exc):
    """What to tell the person at the terminal: only messages written here, others may repeat a file's content."""
    if isinstance(exc, subprocess.CalledProcessError):
        program = exc.cmd if isinstance(exc.cmd, str) else exc.cmd[0]
        return f"the program {Path(program).name} ended with status {exc.returncode}"
    return str(exc) if type(exc) in (ValueError, Undelivered, BadConfig) else type(exc).__name__


def same_server(root, args):
    """Only the server that this node was enrolled with may move: its CA certificate is the one the node has."""
    if args.stage_only:
        raise ValueError("--server-moved cannot be combined with --stage-only")
    return bool(args.credentials) and (args.credentials / "ca.crt").read_bytes() == (root / "ca.crt").read_bytes()


def restart(service):
    systemctl("restart", service)
    time.sleep(3)
    systemctl("is-active", "--quiet", service)


def enrolled(root):
    """Whether this account has what the node signs in with."""
    return (root / "ca.crt").is_file() and (root / "mqtt.password").is_file()


@contextlib.contextmanager
def working(root, action):
    """Nobody else works on this node meanwhile. A first installation that fails before the node has anything of its own
    leaves no directory that looks like a node."""
    with (root / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.fstat(lock.fileno()).st_nlink:  # a first install that failed has just deleted it
            raise BlockingIOError
        HELD[:] = [lock.fileno()]
        try:
            yield
        except BaseException:
            if action == "install":
                with contextlib.suppress(OSError):  # each only if it is empty; pi_deploy.py clears its own
                    if (root / "releases").exists():
                        (root / "releases").rmdir()
                    if all(p.name == "install.lock" or RECEIVED.fullmatch(p.name) for p in root.iterdir()):
                        (root / "install.lock").unlink()
                        root.rmdir()
            raise
        finally:
            HELD.clear()


@contextlib.contextmanager
def or_gone(release, made):
    """If what is done with a version fails that was `made` by this very run, it goes: the next try makes it anew."""
    try:
        yield
    except BaseException:
        if made:
            discard(release)
        raise


def install(args):
    node = check_node(args.node)
    root = Path.home() / ".local/share/signalweave" / node
    service = f"signalweave-edge-{node}.service"
    path = Path.home() / ".config/systemd/user" / service
    if args.action == "install":
        check_settings(args)
    if args.action == "check":
        found = check(args, args.credentials and args.credentials / "ca.crt")
        return {"checks": found, "text": shown(found), "ok": all(state != "stop" for state, _, _ in found)}
    if args.action == "install":
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not root.is_dir():
        raise ValueError(f"there is no node {node} in this account")
    if not own(root):
        raise ValueError(NOT_OWN)
    for name in ("edge.toml", "broker.json", "ca.crt", "mqtt.password", "command.key", "install.lock"):
        if (root / name).is_symlink():
            raise ValueError("linked enrollment file")
    if args.action == "run":
        current = selected(root, "current")
        if not current:
            raise ValueError("no active release")
        validate(root, current, node, sensors=False)
        python, env = runtime(root, current, node)
        replace(root / STARTED, fingerprint(root).encode())
        os.chdir(root)
        os.execve(python, [python, "-P", "-m", "signalweave_edge.main", str(root / "edge.toml")], env)
    with working(root, args.action):
        made = False
        old = selected(root, "current")
        if args.action == "status":
            return status(root, node, service)
        if path.is_symlink() or path.exists() and path.read_text() != unit(node):
            raise ValueError("existing unit is not managed by this installer")
        if args.action == "remove":
            remove(root, service, path, args.discard)
            return {"node": node, "removed": True}
        if args.action == "sensor":
            settings = json.loads(args.settings.read_text()) if args.settings else []
            text, works = change_sensor(root, node, service, args.words, (args.set or []) + settings)
            return {"node": node, "text": text, "works": works}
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
            moved = binding.exists() and json.loads(binding.read_text()) != address
            if old:  # the two differ after a move that was cut off: repeating it repairs that
                before = record(root / "releases" / old)
                moved = moved or before is not None and any(before[key] != value for key, value in address.items())
            if moved and not (args.server_moved and same_server(root, args)):
                raise ValueError(MOVED)
            material = {}
            for name, source in (("ca.crt", "ca.crt"), ("mqtt.password", node + ".password"),
                                 ("command.key", node + ".key")):
                local = root / name
                if name == "command.key" and not (args.credentials and (args.credentials / source).is_file()):
                    continue  # optional: without it the node takes no settings from the server
                if args.credentials:
                    data = (args.credentials / source).read_bytes()
                    changed = local.exists() and local.read_bytes() != data
                    if not data.strip() or changed and not args.replace_credentials:
                        raise ValueError("refusing empty or changed credentials. If the server made new ones for this "
                                         "node, add --replace-credentials")
                    if changed and args.stage_only:
                        raise ValueError("--replace-credentials cannot be combined with --stage-only")
                    if changed or not local.exists() and not (old and args.stage_only):
                        material[local] = data  # a prepared version gives the active one no key
                elif not local.is_file():
                    raise ValueError(NO_CREDENTIALS)
            if material:
                ssl.create_default_context(cafile=str(args.credentials / "ca.crt"))
            if packages(args) and not args.vision and any(
                    a["type"] == "camera" for a in configured(root) + prepared(root)):
                raise ValueError(f"this node has a camera, and this version would lack its packages. {NO_VISION}")
            found = check(args, args.credentials / "ca.crt" if args.credentials else root / "ca.crt")
            if any(state == "stop" for state, _, _ in found) and not args.no_check:
                raise ValueError("this machine or the server is not ready, and nothing was changed.\n" + shown(found))
            made = stage(root, args)
            for local, data in material.items():
                replace(local, data)
            if not (root / "edge.toml").exists():
                # Publish the initial binding only after first-run configuration succeeds.
                with or_gone(root / "releases" / target, made):
                    python, env = runtime(root, target, node, initial_address=address)
                    done = child([python, "-P", "-m", "signalweave_edge.firstrun", "init", "--config",
                                           str(root / "edge.toml"), "--node-id", node], env=env, cwd=root,
                                          capture_output=True, text=True, timeout=45)
                    if done.returncode:
                        why = (done.stderr.strip().splitlines() or ["no reason given"])[-1][:300]
                        raise ValueError(f"the new version could not write its first settings: {why}")
            if not binding.exists():
                replace(binding, json.dumps(address).encode())
        if args.stage_only:
            with or_gone(root / "releases" / target, made):
                validate(root, target, node)
            return {"staged": target, "active": old}
        kept, switched = (root / "broker.json").read_bytes(), False
        sensors = (root / "edge.toml").read_bytes()
        try:
            if args.action == "install":
                if json.loads(kept) != address:
                    replace(root / "broker.json", json.dumps(address).encode())
                if args.model:
                    (root / "models").mkdir(exist_ok=True)
                    if not (root / "models" / MODEL).is_file() or (
                            root / "models" / MODEL).read_bytes() != args.model.read_bytes():
                        replace(root / "models" / MODEL, args.model.read_bytes())
                if wanted := offers(args):
                    offer(root, target, node, wanted)
            with or_gone(root / "releases" / target, made):
                validate(root, target, node)
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                replace(path, unit(node).encode())
            systemctl("daemon-reload")
            ran = quiet("systemctl", "--user", "is-active", service)[1] == "active"
            fresh = old != target or not ran or outdated(root)
            if old != target:
                switched = True
                point(root, "current", target)
            systemctl("enable", service)
            if fresh:
                restart(service)
        except BaseException:
            if (root / "broker.json").read_bytes() != kept:
                replace(root / "broker.json", kept)
            if (root / "edge.toml").read_bytes() != sensors:
                replace(root / "edge.toml", sensors)
            if switched and old:
                point(root, "current", old)
                restart(service)
            elif switched:
                (root / "current").unlink(missing_ok=True)
                systemctl("disable", "--now", service)
            raise
        (root / "releases" / target / RAN).touch()
        if old and old != target and (root / "releases" / old).is_dir():  # else somebody deleted it
            (root / "releases" / old / RAN).touch()
            point(root, "previous", old)
        if args.action == "install":
            prune(root)
            if not probe()["linger"]:
                quiet("loginctl", "enable-linger")  # allowed without root on some systems; `status` says how it stands
        got = {"node": node, "release": target, "unit": service, "active": True, "restarted": fresh,
               "waited": fresh and not args.no_wait, "not_connected": None,
               "confirmed_s_ago": last_confirmed(root), **probe()}
        if args.action == "rollback" and old != target and chosen(root, old) and not chosen(root, target):
            got["ignored"] = sorted(chosen(root, old))
        if got["waited"]:
            got["not_connected"] = delivered(root, service, started_at(service) or time.time() - 3)
        return got


def only_node():
    """The one node of this account, for the actions that look after it."""
    base = Path.home() / ".local/share/signalweave"
    names = sorted(p.name for p in base.glob("*") if p.is_dir() and NODE.fullmatch(p.name)) if base.is_dir() else []
    if len(names) != 1:
        raise ValueError("say which node with --node: " + (", ".join(names) or "none is installed in this account"))
    return names[0]


def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=("probe", "packages", "clear", "check", "install", "status", "logs", "sensor",
                                       "rollback", "remove", "run"))
    ap.add_argument("words", nargs="*", help="for sensor: list, use <id> <type>, remove <id>, "
                                               "offer <id> <type> [name], or withdraw <id> <name>")
    ap.add_argument("--offer", action="append", metavar="SENSOR=TYPE",
                    help="also let the dashboard choose this for the sensor, for example cam=camera,wx=absent")
    ap.add_argument("--node")
    ap.add_argument("--release")
    ap.add_argument("--python", type=Path, help="use this interpreter and its packages; none are installed")
    ap.add_argument("--wheels", type=Path, help="install the packages from this directory, without internet; "
                    "their hashes have to be those of this version's list")
    ap.add_argument("--vision", action="store_true", help="also install the packages for a camera")
    ap.add_argument("--model", type=Path, help=argparse.SUPPRESS)
    ap.add_argument("--broker")
    ap.add_argument("--port", type=int, default=8883)
    ap.add_argument("--credentials", type=Path)
    ap.add_argument("--replace-credentials", action="store_true")
    ap.add_argument("--server-moved", action="store_true", help="the same server has another address or port now")
    ap.add_argument("--stage-only", action="store_true")
    ap.add_argument("--no-check", action="store_true", help="install although a check says stop")
    ap.add_argument("--no-wait", action="store_true", help="do not wait until the server confirms an event")
    ap.add_argument("--set", action="append", metavar="KEY=VALUE",
                    help="for sensor use or offer: a setting of the new type")
    ap.add_argument("--settings", type=Path, help=argparse.SUPPRESS)  # a JSON list of what --set would have
    ap.add_argument("--discard", action="store_true", help="for remove: delete events the server never confirmed")
    ap.add_argument("--lines", type=int, default=50, help="for logs")
    ap.add_argument("--follow", action="store_true", help="for logs")
    ap.add_argument("--json", action="store_true")
    return ap


def said(action, got):
    """The result for a person."""
    if "text" in got:
        return got["text"]
    if action == "status":
        return describe(got)
    if got.get("removed"):
        return (f"{got['node']} is removed from this machine. On the server, take away its account: "
                f"python3 scripts/init_secrets.py secrets --revoke {got['node']}, then restart the broker.")
    if "staged" in got:
        return f"{got['staged']} is ready, and not switched on. Active: {got['active'] or 'none'}."
    out = f"{got['node']} runs {got['release']}"
    if not got["waited"]:
        age = got["confirmed_s_ago"]
        out += ("" if got["restarted"] else ". Nothing had to be restarted") + (
            ". The server has not confirmed anything yet." if age is None else
            f". The last event that the server confirmed was sent {ago(age)}.")
    elif got["not_connected"]:
        out += (f", but the server has not confirmed any data yet. The node keeps trying and loses nothing.\n"
                f"  Its log says: {got['not_connected']}")
    else:
        out += " and the server confirms its data."
    if got.get("ignored"):
        out += ("\n  This version does not know what was chosen in the dashboard, so it uses what is installed for: "
                + ", ".join(got["ignored"]))
    if not got["linger"]:
        out += ("\n  It will not start by itself after a reboot. On the Pi run: sudo loginctl enable-linger "
                + pwd.getpwuid(os.getuid()).pw_name)
    return out


def main():
    ap = parser()
    args = ap.parse_intermixed_args()
    if args.action in ("install", "run", "clear") and not args.node:
        ap.error("--node required")
    os.umask(0o077)
    try:
        if args.action == "probe":
            root = Path.home() / ".local/share/signalweave" / check_node(args.node or "check")
            print(json.dumps(probe() | {"processor": processor(), "python": "{}.{}".format(*sys.version_info[:2]),
                                        "glibc": glibc(), "room_mib": room(root), "enrolled": enrolled(root)}))
            return 0
        if args.action == "clear":
            clear(Path.home() / ".local/share/signalweave" / check_node(args.node))
            return 0
        if args.action == "packages":  # whether --wheels has them, before the server makes an account
            here, _, why = from_folder(args)
            print(why or f"The folder has the packages for {here}.", file=sys.stderr)
            return 1 if why else 0
        args.node = args.node or ("check" if args.action == "check" else only_node())
        if args.action == "logs":
            follow = ["-f"] if args.follow else []
            return subprocess.run(["journalctl", f"_SYSTEMD_USER_UNIT=signalweave-edge-{check_node(args.node)}.service",
                                   "--no-pager", "-n", str(args.lines), *follow]).returncode
        got = install(args)
        print(json.dumps(got) if args.json else said(args.action, got))
        age = got.get("confirmed_s_ago")
        silent = got.get("restarted") is False and (age is None or age > 2 * QUIET_S)
        if got.get("not_connected") or silent or got.get("works") is False:
            return NOT_YET
        return 0 if got.get("ok", True) else 1
    except KeyboardInterrupt:
        return 130
    except BlockingIOError:
        print("Another command is working on this node. Try again when it is done.", file=sys.stderr)
    except (KeyError, TypeError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        why = reason(exc)
        if args.action == "run" and isinstance(exc, BadConfig):
            why = "the configuration cannot be used. The status command says why"
        print(f"Edge {args.action} failed: {why}", file=sys.stderr)
    return 78 if args.action == "run" else 1


if __name__ == "__main__":
    sys.exit(main())
