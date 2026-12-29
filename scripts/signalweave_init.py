#!/usr/bin/env python3
"""Set up a SignalWeave server in one command, and check a host before you do.

    python3 scripts/signalweave_init.py                    # preflight, secrets and certificates, start the stack,
                                                          # first admin account; prints the URL and CA path
    python3 scripts/signalweave_init.py --check            # the preflight alone: reads and probes, changes nothing
    python3 scripts/signalweave_init.py --check --json     # the same, machine readable (see docs/DEPLOYMENT.md)
    python3 scripts/signalweave_init.py --host server.lan --node porch     # extra certificate name, a node account
    python3 scripts/signalweave_init.py --bind 192.168.1.50                      # this machine's address, on a network
                                                          # without a router (docs/INSTALL.md)
    python3 scripts/signalweave_init.py --node porch --bundle DIR                # no internet: the images come from a
                                                          # folder that offline_bundle.py made (experimental)
    python3 scripts/signalweave_init.py --online          # a server from a bundle may download again from now on
    python3 scripts/signalweave_init.py --check --camera /dev/video0 --node porch   # edge side: camera and node id
    python3 scripts/signalweave_init.py --save-profile setup.toml --api-port 9443 --host sw.lan   # keep the choices
    python3 scripts/signalweave_init.py --profile setup.toml                     # repeat them on another server
    python3 scripts/signalweave_init.py --reset-second-step    # the admin lost the phone and the recovery codes

Back up, restore, upgrade and roll back a server: scripts/server_upkeep.py. Running this script again keeps the image
that is there, so it does not start the code of a newer source tree. It says so if the image is from another source;
--rebuild builds it anew for a first install.

It reuses scripts/init_secrets.py (same files, same layout, same compose file) and the account store of the API
(`python -m signalweave_api.users`). Running it again changes nothing that works: an existing secret, certificate or
account is never replaced or rotated unless you say so (`--reissue-certs`, `--reset-admin`). A half-finished earlier
run is completed. The first admin password is made here from the operating system's random source, goes to the API's
account tool on its standard input (never a command line), is stored there only as a salted hash, and is printed once,
to a terminal. If standard output is not a terminal it is not printed and no account is made.

The preflight sends no packet off this machine and makes no network call. It opens no camera unless you pass `--camera`.
The camera frame-rate probe is a quick check of 10 seconds, NOT a benchmark: it makes nothing `proven` (AGENTS.md).
"""
from __future__ import annotations

import argparse
import contextlib
import functools
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from dataclasses import replace as dataclass_replace
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import available_timezones

sys.path.insert(0, str(Path(__file__).resolve().parent))
import init_secrets  # noqa: E402  (same directory)
from init_secrets import Busy, NoLock, alone  # noqa: E402


def _load_setup_profile():
    """apps/edge/signalweave_edge/setup_profile.py by path: it uses the standard library only, so this works on a
    host where SignalWeave is not installed (the package's __init__ would pull in the whole edge)."""
    import importlib.util
    path = Path(__file__).resolve().parent.parent / "apps/edge/signalweave_edge/setup_profile.py"
    spec = importlib.util.spec_from_file_location("signalweave_setup_profile", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look the module up
    spec.loader.exec_module(mod)
    return mod


sp = _load_setup_profile()

ROOT = Path(__file__).resolve().parent.parent
PROJECT = "signalweave"   # the compose project name; --project changes it (several installs, tests)
IMAGE = "signalweave:local"
ADMIN = "admin"
SCHEMA = 1
STATUSES = ("pass", "warn", "fail", "not_checked")
HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
EXPECTED = ("ca.crt", "ca.key", "broker.crt", "broker.key", "api.crt", "api.key", "passwd", "acl", "clients.json",
            "core.password", "metrics-token")
MIN_YEAR, MAX_YEAR = 2025, 2100
GIB = 1024 ** 3
# an image of a release says its version in its name, and one that an upgrade kept the begin of its id
VERSION_TAG = re.compile(r"(?:localhost/)?signalweave:([0-9][0-9a-z.]*-(?:[0-9a-f]{12,40}|nogit)(?:-\w+)?)", re.I)
BUILT_TAG = re.compile(r"(?:localhost/)?signalweave:([0-9][0-9a-z.]*-([0-9a-f]{12,40}|nogit))")  # of a commit
KEPT_TAG = re.compile(r"(?:localhost/)?signalweave:kept-([0-9a-f]{12})")
IMAGE_KEY, BROKER_KEY, PULL_KEY = "SW_IMAGE", "SW_BROKER_IMAGE", "SW_PULL"

# The closed set of check ids, each with its fixed wording per status: (text, fix step or None). Nothing from the
# environment goes into these strings. `detail` (terminal only, never in --json) carries local facts.
MESSAGES: dict[str, dict[str, tuple[str, str | None]]] = {
    "runtime": {
        "pass": ("A container engine and a compose tool were found.", None),
        "fail": ("No container engine with a compose tool was found.",
                 "Install podman and podman-compose (docs/DEPLOYMENT.md), then run this again."),
    },
    "rootless": {
        "pass": ("The container engine runs without root.", None),
        "warn": ("The container engine runs as root; the stack is verified only rootless.",
                 "Use rootless podman (docs/DEPLOYMENT.md)."),
        "not_checked": ("Not checked: there is no container engine, or it did not answer.",
                        "Install podman and run this again."),
    },
    "openssl": {
        "pass": ("openssl was found, so certificates can be made.", None),
        "fail": ("openssl was not found, so certificates cannot be made.", "Install openssl, then run this again."),
    },
    "git": {
        "pass": ("git was found, so the version of this folder is known.", None),
        "warn": ("git was not found, so it is not known which version this folder is.",
                 "Install git: updates and bundles need it."),
        "fail": ("git was not found, and an install from a bundle needs it.", "Install git, then run this again."),
    },
    "bundle": {
        "pass": ("Every file of the bundle is as it was when it was made, and it is for this folder. This does not say "
                 "who made it.", None),
        "fail": ("The bundle cannot be used: it is damaged, not complete, or made for another version.",
                 "Copy the bundle again, or use this folder in the bundle's version (docs/INSTALL.md)."),
        "not_checked": ("Not checked: no bundle was given.", None),
    },
    "ports": {
        "pass": ("The dashboard and broker ports are free.", None),
        "warn": ("The dashboard and broker ports are held by this install's running stack.", None),
        "fail": ("A needed port is already in use.",
                 "Stop what uses it, or choose other ports with --api-port and --mqtt-port."),
    },
    "disk": {
        "pass": ("There is plenty of free disk space (2 GiB or more).", None),
        "warn": ("Free disk space is low (under 2 GiB).", "Free some space on the disk that holds the install."),
        "fail": ("Free disk space is very low (under 500 MiB).", "Free some space on the disk that holds the install."),
    },
    "storage_path": {
        "pass": ("The install directory and secrets directory can be written.", None),
        "fail": ("The install directory or secrets directory cannot be written.",
                 "Run as the owner of the directory, or choose a writable one with --secrets."),
    },
    "clock": {
        "pass": ("The system clock is plausible.", None),
        "fail": ("The system clock is far off (before 2025 or after 2100); certificates would be wrong.",
                 "Set the date and time, turn on NTP, then run this again."),
    },
    "ntp": {
        "pass": ("The clock is synchronised by NTP.", None),
        "warn": ("The clock is not synchronised by NTP.", "Turn on NTP (for example: timedatectl set-ntp true)."),
        "not_checked": ("Not checked: this platform does not report NTP state.", None),
    },
    "lan_address": {
        "pass": ("The certificates will carry the LAN address and the names you gave.", None),
        "warn": ("The LAN address is missing, not a private one, or an existing certificate does not carry it or "
                 "has expired (or ends within 30 days).",
                 "Pass the address or name edges will use with --host; to replace old certificates add "
                 "--reissue-certs. Init binds a public address only with --allow-public-bind."),
        "fail": ("A name given with --host is not a valid host name or address.",
                 "Use letters, digits, dots and hyphens, or an IP address."),
    },
    "existing_install": {
        "pass": ("Install state was read: init creates what is missing and keeps everything that exists.", None),
        "warn": ("A half-finished earlier install was found; init completes it and keeps what exists.",
                 "Run init (without --check) to complete it."),
    },
    "server_image": {
        "pass": ("The server image is built from this source folder, or init will build it.", None),
        "warn": ("The server image on this machine is from another source than this folder, or does not say from "
                 "which: the server may run other code.",
                 "On a server that is in use: python3 scripts/server_upkeep.py upgrade. For a first install add "
                 "--rebuild to the init command, which builds the image anew."),
        "not_checked": ("Not checked: there is no container engine, it did not answer, the image is gone, or "
                        "this folder has changes that are not committed, or no git history, to compare with.", None),
    },
    "camera_device": {
        "pass": ("The camera device exists and can be read.", None),
        "fail": ("The camera device was not found or cannot be read.",
                 "Check the cable and the device path, and that your user may read it."),
        "not_checked": ("Not checked: no camera was selected.", "Pass --camera /dev/videoN to check one."),
    },
    "camera_fps": {
        "pass": ("In a 10 second quick check frames came at 5 per second or more. This is not a benchmark.", None),
        "warn": ("In a 10 second quick check frames came at under 5 per second. This is not a benchmark.",
                 "Try another USB port or cable, or close other programs using the camera."),
        "fail": ("In a 10 second quick check almost no frames came. This is not a benchmark.",
                 "Try another USB port or cable, or close other programs using the camera."),
        "not_checked": ("Not checked: no camera was selected, it did not pass, or OpenCV is not installed.", None),
    },
    "node_conflict": {
        "pass": ("This node id is not in use on this server.", None),
        "warn": ("This node id is already in use on this server.",
                 "Give the new node another id, or stop the other edge first (reusing it is for replacing that node)."),
        "fail": ("This node id is not valid.", "Use lowercase letters, digits and hyphens, starting with a letter."),
        "not_checked": ("Not checked: no node id was given, or this host has no install to compare with.", None),
    },
}
CHECK_IDS = tuple(MESSAGES)

# Other fixed wordings for a status, where the one above would not say what is wrong: by check id and case.
CASES: dict[tuple[str, str], tuple[str, str]] = {
    ("bundle", "engine"): (
        "An install from a bundle needs podman with podman-compose.", "Install both, then run this again."),
    ("bundle", "processor"): (
        "The server image in a bundle is for amd64 (x86_64), and this machine is another kind.",
        "Use an amd64 computer as the server, or install with internet, without --bundle."),
    ("bundle", "no_answer"): (
        "podman does not say which images it has. That is no fault of the bundle.",
        "See what podman image ls says, and repair that. Then run this again with the same bundle."),
    ("bundle", "changed"): (
        "Files of this folder are not as in the bundle's version, and they decide what would run.",
        "Look at them with git status, git diff and git ls-files -v (a small letter or S: git does not look at it). "
        "Undo the changes, or install from a fresh clone of the bundle."),
    ("bundle", "no_room"): (
        "There is not enough free disk space to load the images of the bundle.",
        "Free space where podman keeps its images (podman info) and in /var/tmp."),
    ("bundle", "name_taken"): (
        "This machine has another image under a name that an image of the bundle would get.",
        "See with podman ps -a that nothing uses it, then take the name away: podman untag NAME NAME."),
    ("bundle", "in_use"): (
        "With a bundle this command only sets up a new server, and there is a server with data, or the settings file "
        "names another image.",
        "To update a server from a newer bundle: python3 scripts/server_upkeep.py upgrade --bundle DIR "
        "(docs/INSTALL.md). If its server image is lost, run this again without --bundle: that says how to get the "
        "same one back. Do not write another one into the settings file."),
    ("bundle", "left_over"): (
        "The settings file names other images than the bundle has. Under this project name there is no server and no "
        "data.",
        "If the server has another project name, add --project. If there is none, and the file is only what an earlier "
        "try left, take the lines SW_IMAGE, SW_BROKER_IMAGE and SW_PULL out of it and run this again."),
    ("server_image", "from_bundle"): (
        "The server image comes from the bundle.", "See what is said of the bundle."),
    ("lan_address", "no_address"): (
        "This machine has no default route (a network without a router), so it is not known on which address the "
        "server should listen, and none of its own was given.",
        "Look up this machine's address (ip -4 -brief address) and add it to the command, for example --bind "
        "192.168.1.50. For a trial on this computer alone: --bind 127.0.0.1."),
    ("lan_address", "bad_bind"): (
        "The address given with --bind cannot be used: it has to be one IPv4 address that this machine has now.",
        "Give one of the addresses that ip -4 -brief address lists. 0.0.0.0 (every network) is not taken. For a trial "
        "on this computer alone: --bind 127.0.0.1."),
    ("lan_address", "bind_not_used"): (
        "The address given with --bind is not used: the settings file has another one, and it is kept.",
        "To move the server to the new address, run init with --bind and --reissue-certs."),
    ("lan_address", "address_gone"): (
        "The settings file has an address that this machine does not have now, so the server cannot listen on it.",
        "Connect the network, or move the server: run init with --bind ADDRESS and --reissue-certs."),
    ("lan_address", "needs_flag"): (
        "An address on which the server listens, or this machine's towards its default route, is not a private one: "
        "whoever can reach it could connect. Init stops until it gets --allow-public-bind.",
        "If that is meant, add --allow-public-bind to init. If a certificate lacks the address "
        "(certificate_missing_name), run init with --bind ADDRESS, --reissue-certs and --allow-public-bind. If it is "
        "not meant: --bind with a private address of this machine, and --reissue-certs."),
    ("lan_address", "broker_only_here"): (
        "The broker listens on this computer alone (127.0.0.1): no node on another machine can connect.",
        "Right if all nodes run on this computer. Else run init with --bind ADDRESS (this machine's) and "
        "--reissue-certs."),
    ("lan_address", "only_here"): (
        "The server listens on this computer alone (127.0.0.1): no node and no other device can connect.",
        "Right for a trial. For nodes on other machines run init with --bind ADDRESS (this machine's), and with "
        "--reissue-certs if it is installed already."),
}


@dataclass
class Result:
    id: str
    status: str
    detail: str = ""                      # terminal only
    data: dict = field(default_factory=dict)   # numbers, booleans and a validated address only
    case: str | None = None                # another fixed wording, in CASES

    @property
    def wording(self) -> tuple[str, str | None]:
        return CASES[self.id, self.case] if self.case else MESSAGES[self.id][self.status]

    @property
    def text(self) -> str:
        return self.wording[0]

    @property
    def fix(self) -> str | None:
        return self.wording[1]

    def as_json(self) -> dict:
        return {"id": self.id, "status": self.status, "text": self.text, "fix": self.fix, "data": self.data}


@dataclass
class Config:
    secrets_dir: Path
    root: Path = ROOT
    env_file: Path | None = None
    hosts: list[str] = field(default_factory=list)
    nodes: list[str] = field(default_factory=list)
    api_port: int = 8443
    mqtt_port: int = 8883
    profile: str = "server"
    project: str = PROJECT
    camera: str | None = None
    core_db: Path | None = None
    check_only: bool = False
    allow_public_bind: bool = False
    retention: dict[str, int] = field(default_factory=dict)   # days per category, from a setup profile
    timezone: str | None = None   # None: keep what the settings file says, or UTC
    bind: str | None = None       # the address to listen on, as typed; None: see listen_on()
    bundle: Path | None = None    # the folder of an install without internet
    load: list[tuple[Path, str, str]] = field(default_factory=list)  # from it, once it was checked: archive, id, name
    reissue: bool = False         # the settings file is written anew, so it does not decide alone
    drop_hosts: list[str] = field(default_factory=list)  # names a reissue is to leave out of the certificates
    kept_hosts: list[str] = field(default_factory=list)  # names a reissue takes over, see still_wanted()
    update: bool = False          # server_upkeep.py asks, which has its own rules for a server with data

    @property
    def env_path(self) -> Path:
        return self.env_file or self.root / "signalweave.env"

    @property
    def pins(self) -> dict[str, str]:
        """The settings of a server from this bundle: its images, and that nothing is downloaded."""
        return dict(zip((IMAGE_KEY, BROKER_KEY)[-len(self.load):], (name for *_, name in self.load), strict=True),
                    **{PULL_KEY: "never"}) if self.load else {}


def command_env(env: dict[str, str] | None) -> dict[str, str] | None:
    """The environment of a command that gets settings: these, and no SW_ variable of the shell. To compose the shell
    counts for as much as they do, and then it would act on another image or directory than was checked."""
    return {**{k: v for k, v in os.environ.items() if not k.startswith("SW_")}, **env} if env is not None else None


class Host:
    """Everything the preflight learns from the machine goes through here, so tests can fake it. All reads."""

    def which(self, name: str) -> str | None:
        return shutil.which(name)

    def run(self, cmd: list[str], timeout: float = 15, input: str | None = None, env: dict[str, str] | None = None,
            cwd: Path | None = None) -> tuple[int, str] | None:
        """Run a command: (return code, output), or None if it is missing, times out or cannot start. `input` goes
        to its standard input, so a secret never needs to be in `cmd`."""
        if self.which(cmd[0]) is None:
            return None
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=input, check=False,
                                  env=command_env(env), cwd=cwd)
        except (OSError, subprocess.SubprocessError):
            return None
        return done.returncode, (done.stdout or "") + (done.stderr or "")

    def feed(self, cmd: list[str], write, timeout: float = 1800, into=None,
             cwd: Path | None = None) -> tuple[int, str] | None:
        """Run a command as `run` does, with what `write` puts into its standard input. What it puts out goes to the
        file `into`, if there is one, and what it complains about to this program's. It does not outlive this: podman
        runs itself a second time, so its whole process group, which is made here, is ended, also when the first of them
        is gone already. Until that one is waited for, its number, which is the group's, is nobody else's."""
        process, stop, expired, over = None, False, False, False

        def end() -> None:
            nonlocal over
            if process and not over:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                over = True  # so that the clock does nothing later, if an interrupt ends the cleaning up

        def too_late() -> None:
            nonlocal expired
            expired = True
            end()

        def interrupted(*_) -> None:
            """The command goes first, whatever this program is doing then: also at a second Ctrl-C while it cleans up.
            While the command is being started there is nothing to end yet, so that is finished first."""
            nonlocal stop
            stop = True
            if process:
                end()
                raise KeyboardInterrupt
        usual = signal.getsignal(signal.SIGINT) is signal.default_int_handler and (
            threading.current_thread() is threading.main_thread())
        try:
            with tempfile.TemporaryFile() as said:  # a pipe that nobody reads yet would stop it
                if usual:
                    signal.signal(signal.SIGINT, interrupted)
                late = threading.Timer(timeout, too_late)
                late.daemon = True
                try:
                    process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=into or said,
                                               stderr=None if into else subprocess.STDOUT,
                                               env=command_env(None), cwd=cwd, start_new_session=True)
                    if stop:
                        raise KeyboardInterrupt
                    late.start()
                    with contextlib.suppress(BrokenPipeError):  # it ended early, and says why
                        write(process.stdin)
                        process.stdin.close()
                    how = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
                    # what it leaves running after a success, such as podman's own helper, is meant to stay
                    over = not expired and (how.si_code, how.si_status) == (os.CLD_EXITED, 0)
                finally:
                    end()
                    late.cancel()
                    over = True
                    if process:
                        with contextlib.suppress(BrokenPipeError):
                            process.stdin.close()
                        process.wait()
                if stop:  # `write` can have taken the interrupt for something else
                    raise KeyboardInterrupt
                said.seek(0)
                return process.returncode or -9 * expired, said.read().decode(errors="replace")
        except OSError:
            if stop:
                raise KeyboardInterrupt from None
            return None
        finally:
            if usual:
                signal.signal(signal.SIGINT, signal.default_int_handler)

    def machine(self) -> str:
        return os.uname().machine

    def device(self, path: Path) -> int:
        return os.stat(path).st_dev

    def free_bytes(self, path: Path) -> int | None:
        try:
            st = os.statvfs(path)
        except OSError:
            return None
        return st.f_bavail * st.f_frsize

    def writable(self, path: Path) -> bool:
        return os.access(path, os.W_OK | os.X_OK)

    def port_free(self, addr: str, port: int) -> bool:
        """Bind and release, local only. Nothing is sent."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as container engines bind: TIME_WAIT is not busy
            try:
                s.bind((addr, port))
            except OSError:
                return False
        return True

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def lan_address(self) -> str | None:
        """The address the kernel would use for a route outside, found without sending anything: connect() on a UDP
        socket only picks a route. 192.0.2.1 is reserved for documentation (RFC 5737) and never answers."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            try:
                s.connect(("192.0.2.1", 9))
                return s.getsockname()[0]
            except OSError:
                return None

    def own_address(self, addr: str) -> bool:
        """Whether this machine has the IPv4 address now, found without sending anything: for an own address the kernel
        picks that address as the sender too. (Binding a socket would also work for broadcast addresses.)"""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            try:
                s.connect((str(ipaddress.IPv4Address(addr)), 9))
                return s.getsockname()[0] == addr
            except (OSError, ValueError):
                return False

    def is_char_device(self, path: str) -> bool:
        try:
            return stat.S_ISCHR(os.stat(path).st_mode) and os.access(path, os.R_OK)
        except OSError:
            return False

    def probe_fps(self, device: str, seconds: float) -> float | None:
        """Frames per second over `seconds`, or None if OpenCV is missing. Frames are counted and dropped."""
        try:
            import cv2  # type: ignore
        except ImportError:
            return None
        cap = cv2.VideoCapture(device)
        frames, start = 0, time.monotonic()
        try:
            while time.monotonic() - start < seconds:
                ok, _ = cap.read()
                frames += 1 if ok else 0
                if not ok:
                    time.sleep(0.05)
        finally:
            cap.release()
        return frames / seconds

    def sleep(self, s: float) -> None:
        time.sleep(s)


# ---------------------------------------------------------------- engine

def engine_of(host: Host) -> tuple[str, list[str]] | None:
    """(engine, compose command) for the first usable pair."""
    if host.which("podman") and host.which("podman-compose"):
        return "podman", ["podman-compose"]
    if host.which("docker"):
        probe = host.run(["docker", "compose", "version"])
        if probe and probe[0] == 0:
            return "docker", ["docker", "compose"]
    return None


def container_id(host: Host, engine: str, service: str, project: str = PROJECT) -> str | None:
    got = host.run([engine, "ps", "-q", "--filter", f"label=com.docker.compose.project={project}",
                    "--filter", f"label=com.docker.compose.service={service}"])
    if not got or got[0] != 0:
        return None
    ids = got[1].split()
    return ids[0] if ids else None


def stack_running(host: Host, engine: str, project: str = PROJECT) -> bool:
    return container_id(host, engine, "api", project) is not None


def own_ports(host: Host, engine: str, project: str) -> set[tuple[str, int]]:
    """(address, port) that running containers of this install hold, also before its dashboard runs."""
    got = host.run([engine, "ps", "--filter", f"label=com.docker.compose.project={project}", "--format", "{{.Ports}}"])
    found = re.findall(r"(\S*):(\d+)(?:-(\d+))?->", got[1]) if got and got[0] == 0 else []
    return {(LOOPBACK if address == "localhost" else address.strip("[]"), port) for address, first, last in found
            for port in range(int(first), int(last or first) + 1)}


# ---------------------------------------------------------------- the preflight (read only)

def secrets_state(d: Path) -> str:
    """none | partial | complete, by the files init_secrets makes."""
    have = [(d / n).exists() for n in EXPECTED]
    return "none" if not any(have) else "complete" if all(have) else "partial"


def cert_names(host: Host, crt: Path) -> set[str] | None:
    got = host.run(["openssl", "x509", "-in", str(crt), "-noout", "-ext", "subjectAltName"])
    if not got or got[0] != 0:
        return None
    return set(re.findall(r"(?:IP Address|DNS):([^,\s]+)", got[1]))


_MONTHS = {m: i for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}
EXPIRY_WARN_DAYS = 30  # a kept certificate that ends within this many days is reported


def cert_ends(host: Host, crt: Path) -> datetime | None:
    """The end date of a certificate (UTC), or None when it cannot be read. `openssl x509 -enddate` prints
    `notAfter=Mar  2 12:00:00 2029 GMT`; parsed by hand so that the locale does not matter."""
    got = host.run(["openssl", "x509", "-in", str(crt), "-noout", "-enddate"])
    m = re.search(r"notAfter=(\w{3})\s+(\d+) (\d\d):(\d\d):(\d\d) (\d{4})", got[1]) if got and got[0] == 0 else None
    if not m or m.group(1) not in _MONTHS:
        return None
    mon, day, hh, mm, ss, year = m.group(1), *map(int, m.groups()[1:])
    return datetime(year, _MONTHS[mon], day, hh, mm, ss, tzinfo=timezone.utc)


def wanted_names(cfg: Config, *binds: str | None) -> list[str]:
    names = list(dict.fromkeys([*cfg.hosts, *cfg.kept_hosts]))
    for addr in filter(usable, binds):
        if addr != LOOPBACK and addr not in names:  # 127.0.0.1 is in every certificate
            names.append(addr)
    return names


def covered_names(host: Host, cfg: Config) -> list[str]:
    """The names that the settings file and the current certificates carry, without those every certificate has."""
    env = read_env(cfg.env_path) if cfg.env_path.exists() else {}
    names = env.get("SW_HOSTNAME", "").split(",")
    for crt in ("broker.crt", "api.crt"):
        if (cfg.secrets_dir / crt).exists():
            names += sorted(cert_names(host, cfg.secrets_dir / crt) or ())
    return [n for n in dict.fromkeys(n.strip() for n in names) if n not in ("", "localhost", "mqtt", "api", LOOPBACK)]


def still_wanted(host: Host, cfg: Config, names: list[str]) -> list[str]:
    """Those of the covered names that a reissue takes over: a renewal must not take a name away unasked. Not one of
    --drop-host, not one that cannot go in a certificate, and not the address that the server listened on and that this
    machine no longer has."""
    env = read_env(cfg.env_path) if cfg.env_path.exists() else {}
    listened = set(binds_of(env)) if env else set()
    dropped = {n.lower() for n in cfg.drop_hosts}
    return [n for n in names if HOST_RE.match(n) and n.lower() not in dropped
            and not (n in listened and usable(n) and not host.own_address(n))]


LOOPBACK = "127.0.0.1"
CHOSEN = "SW_BIND_CHOSEN"  # in the settings file: the address came from --bind, so a reissue does not go by the route


def usable(addr: str | None) -> str | None:
    """An IPv4 address that a server can be bound to and reached at, else None."""
    try:
        ip = ipaddress.IPv4Address(addr or "")
    except ValueError:
        return None
    return None if ip.is_unspecified or ip.is_multicast or ip.is_loopback and addr != LOOPBACK else addr


def is_public(addr: str) -> bool:
    """Whether listening there can be open to more than a private network. What cannot be read counts as that."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return True
    return ip.is_unspecified or not ip.is_private


def binds_of(env: dict[str, str]) -> tuple[str, str]:
    """What compose binds broker and dashboard to with these settings. Without the lines: 127.0.0.1."""
    return env.get("SW_MQTT_BIND") or LOOPBACK, env.get("SW_API_BIND") or LOOPBACK


@dataclass(frozen=True)
class Listen:
    binds: tuple[str, ...]  # of broker and dashboard; two addresses only if the file was edited by hand; () not known
    source: str    # bind | file | route | host, or none: nothing says where, and init must not guess
    lan: str | None = None  # this machine's address towards the default route, if there is one
    chosen: bool = False    # the address in the file came from --bind, or --bind is given now

    @property
    def address(self) -> str | None:
        """The one to show: of two, the one that more can reach."""
        far = set(self.binds) - {LOOPBACK} or set(self.binds)
        return usable(min(far, key=lambda a: (not is_public(a), a), default=None))

    @property
    def need_consent(self) -> list[str]:
        """What --allow-public-bind is asked for. Towards a default route that is public also if the file has a private
        address, unless somebody chose that."""
        return [*self.binds, *([self.lan] if self.source == "file" and self.lan and not self.chosen else [])]

    @property
    def served(self) -> list[str]:
        """The addresses that others connect to, which the certificates have to carry."""
        everywhere = [self.lan] if "0.0.0.0" in self.binds and self.lan else []
        return [a for a in dict.fromkeys([*self.binds, *everywhere]) if usable(a) and a != LOOPBACK]


def listen_on(host: Host, cfg: Config) -> Listen:
    """Where broker and dashboard listen: the one answer for the check, a first install, a re-run and a reissue."""
    def at(addr: str, source: str) -> Listen:
        return Listen((addr, addr), source, lan)

    lan = host.lan_address()
    try:
        ipaddress.ip_address(lan or "")
    except ValueError:
        lan = None
    try:
        env = read_env(cfg.env_path)
        binds = binds_of(env)
    except (OSError, ValueError):
        env, binds = {}, ()
    chosen = env.get(CHOSEN) in binds
    if os.path.lexists(cfg.env_path) and not cfg.reissue:  # the file is kept, and compose goes by it
        return Listen(binds, "file", lan, chosen or cfg.bind is not None)
    if cfg.bind is not None:
        return at(cfg.bind, "bind")
    kept = usable(binds[0]) if len(set(binds)) == 1 else None  # a reissue writes one address for both: do not guess
    here = kept is not None and host.own_address(kept)
    if chosen and here:
        return at(kept, "file")
    if lan:
        return at(lan, "route")
    if here and kept != LOOPBACK:
        return at(kept, "file")
    for name in cfg.hosts:  # 127.0.0.1 only if it is said with --bind
        if usable(name) and name != LOOPBACK and host.own_address(name):
            return at(name, "host")
    return at(kept, "file") if kept == LOOPBACK else Listen((), "none", lan)


def used_node_ids(cfg: Config) -> tuple[set[str], bool]:
    """Node accounts of this install, and (if --core-db) node ids in that database. The second value is False when
    the database was asked for and could not be read, so the caller says 'not checked' and never a pass.

    Read-only means no file is created or changed. SQLite creates `-shm` and `-wal` beside a database in WAL mode
    even for a read-only open, unless it is opened `immutable`. With no `-wal` file there is nothing in the log to
    miss, so `immutable=1` reads exactly the committed data and touches nothing; with a `-wal` file the ordinary
    read-only open creates nothing, because both files exist (and if it cannot, that is 'not checked')."""
    ids: set[str] = set()
    clients = cfg.secrets_dir / "clients.json"
    try:
        ids |= {u for u in json.loads(clients.read_text()) if u not in ("core", "homeassistant")}
    except (OSError, ValueError):
        pass
    if not (cfg.core_db and cfg.core_db.exists()):
        return ids, True
    import sqlite3
    wal = cfg.core_db.with_name(cfg.core_db.name + "-wal")
    shm = cfg.core_db.with_name(cfg.core_db.name + "-shm")
    flags = "mode=ro&immutable=1" if not wal.exists() and not shm.exists() else "mode=ro"
    try:
        db = sqlite3.connect(f"file:{cfg.core_db}?{flags}", uri=True, timeout=2)
        try:
            ids |= {r[0] for r in db.execute("SELECT DISTINCT node_id FROM events")}
        finally:
            db.close()
    except sqlite3.Error:
        return ids, False
    return ids, True


def preflight(host: Host, cfg: Config, want: set[str] | None = None) -> list[Result]:
    """Run the checks in `want` (all if None). Reads and probes only."""
    def on(i: str) -> bool:
        return want is None or i in want

    out: list[Result] = []
    eng = engine_of(host)
    listen = listen_on(host, cfg)
    if on("runtime"):
        out.append(Result("runtime", "pass" if eng else "fail", eng[0] if eng else ""))
    if on("rootless"):
        out.append(rootless_check(host, eng))
    if on("openssl"):
        out.append(Result("openssl", "pass" if host.which("openssl") else "fail"))
    if on("git"):
        out.append(Result("git", "pass" if host.which("git") else "fail" if cfg.bundle else "warn"))
    if on("bundle"):
        out.append(bundle_check(host, cfg, eng))
    if on("ports"):
        out.append(ports_check(host, cfg, eng, listen))
    if on("disk") or on("storage_path"):
        out.extend(disk_checks(host, cfg, on))
    if on("clock"):
        now = host.now()
        out.append(Result("clock", "pass" if MIN_YEAR <= now.year <= MAX_YEAR else "fail", data={"year": now.year}))
    if on("ntp"):
        out.append(ntp_check(host))
    if on("lan_address"):
        out.append(lan_check(host, cfg, listen))
    if on("existing_install"):
        state = secrets_state(cfg.secrets_dir)
        kept = f"{state}" + ("" if state == "none" else f", {cfg.secrets_dir}")
        out.append(Result("existing_install", "warn" if state == "partial" else "pass", kept,
                          {"state": state, "env_file": cfg.env_path.exists()}))
    if on("server_image"):
        out.append(image_check(host, cfg, eng) if not cfg.bundle or len(cfg.load) == 1 else Result(
            "server_image", *(("pass", "", {}, "from_bundle") if cfg.load else ("not_checked",))))
    if on("camera_device") or on("camera_fps"):
        out.extend(camera_checks(host, cfg, on))
    if on("node_conflict"):
        out.append(node_check(cfg))
    return out


def rootless_check(host: Host, eng: tuple[str, list[str]] | None) -> Result:
    if not eng:
        return Result("rootless", "not_checked")
    if eng[0] == "podman":
        got = host.run(["podman", "info", "--format", "{{.Host.Security.Rootless}}"])
        if not got or got[0] != 0:
            return Result("rootless", "not_checked")
        return Result("rootless", "pass" if got[1].strip().lower() == "true" else "warn")
    got = host.run(["docker", "info", "--format", "{{.SecurityOptions}}"])
    if not got or got[0] != 0:
        return Result("rootless", "not_checked")
    return Result("rootless", "pass" if "rootless" in got[1] else "warn")


def changed_files(host: Host, root: Path) -> list[str]:
    """What differs from the commit, and what was added to the scripts, where Python could take it for its own."""
    said = host.run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=all"],
                    env={"GIT_OPTIONAL_LOCKS": "0"})
    if not said or said[0]:
        return ["git did not say"]
    marked = host.run(["git", "-C", str(root), "ls-files", "-v"])  # as not to be looked at: status leaves them out
    if not marked or marked[0]:
        return ["git did not say"]
    return [ascii(line[3:]) for line in said[1].splitlines()
            if not line.startswith("??") or line[3:].startswith("scripts/")] + [
        f"{ascii(line[2:])} (git does not look at it)" for line in marked[1].splitlines()
        if line[0] == "S" or line[0].islower()]


def bundle_check(host: Host, cfg: Config, eng: tuple[str, list[str]] | None) -> Result:
    """Everything that would stop an install from this bundle. Loads nothing; what init may load is in `cfg.load`."""
    cfg.load = []
    if not cfg.bundle:
        return Result("bundle", "not_checked")
    if not eng or eng[0] != "podman":
        return Result("bundle", "fail", case="engine")
    if host.machine() != "x86_64":
        return Result("bundle", "fail", host.machine(), case="processor")
    import offline_bundle  # which imports this file
    try:
        found = offline_bundle.usable(cfg.bundle, cfg.root)
        if not found.images:
            raise ValueError("It has only what the Pis need: it was made with --nodes-only")
        load = found.loads()
        sizes = {path: path.stat().st_size for path, *_ in load}
        here = {image: image_id(host, "podman", image) for _, ident, name in load for image in (ident, name)}
    except NoAnswer as exc:
        return Result("bundle", "fail", str(exc), case="no_answer")
    except (ValueError, OSError) as exc:
        return Result("bundle", "fail", str(exc))
    if changed := changed_files(host, cfg.root):
        return Result("bundle", "fail", ", ".join(changed), case="changed")
    wanted = Config(cfg.secrets_dir, load=load).pins
    try:
        kept = read_env(cfg.env_path)
    except (OSError, ValueError):
        kept = {}
    # the same bundle again completes what was cut off, also on a server that runs
    if not cfg.update and any(kept.get(k) != v for k, v in wanted.items()) and (
            kept.get(IMAGE_KEY) or in_use(host, "podman", cfg.project)):
        # a server that was upgraded since gets the broker's image back, and keeps its own: never an older server
        _, broker, name = load[1]
        if any(kept.get(k) != v for k, v in wanted.items() if k != IMAGE_KEY) or not kept.get(IMAGE_KEY) or (
                here[name] == broker or startable(host, "podman", kept[IMAGE_KEY])[0] != "fits"):
            return Result("bundle", "fail",
                          case="in_use" if in_use(host, "podman", cfg.project) else "left_over")
        load = load[1:]
    if taken := [name for _, ident, name in load if here[name] not in (None, ident)]:
        return Result("bundle", "fail", ", ".join(taken), case="name_taken")
    if any(here[ident] is None for _, ident, _ in load):
        store = host.run(["podman", "info", "--format", "{{.Store.GraphRoot}}"])
        # in packed sizes: 3.3 in its store (measured with podman 5.7.0), and twice that while it loads: the archive as
        # it comes in, and its layers
        places = [(store[1].strip() if store and store[0] == 0 else "/", 4),
                  (os.environ.get("TMPDIR") or "/var/tmp", 7)]
        spots = [nearest_existing(Path(place)) for place, _ in places]
        size = sum(sizes[path] for path, ident, _ in load if here[ident] is None)
        one_disk = host.device(spots[0]) == host.device(spots[1])
        for spot, (place, times) in zip(spots, places, strict=True):
            need = (11 if one_disk else times) * size
            if (host.free_bytes(spot) or 0) < need:
                return Result("bundle", "fail", f"{need // 2**20} MiB are needed in {place}",
                              {"need_mb": need // 2**20}, "no_room")
    cfg.load = load
    return Result("bundle", "pass", f"version {found.version}. Compare the fingerprint {found.fingerprint} with what "
                  "its maker told you by another way than the bundle")


def ports_check(host: Host, cfg: Config, eng: tuple[str, list[str]] | None, listen: Listen) -> Result:
    api_port, mqtt_port = cfg.api_port, cfg.mqtt_port
    if cfg.env_path.exists():  # an existing settings file is kept, and compose binds the ports in it
        try:
            kept = read_env(cfg.env_path)
            api_port, mqtt_port = int(kept.get("SW_API_PORT", api_port)), int(kept.get("SW_MQTT_PORT", mqtt_port))
        except (OSError, ValueError):
            pass
    if listen.source == "route" or not listen.binds:
        places = [(a, p) for p in (mqtt_port, api_port) for a in {LOOPBACK, *listen.binds}]
    else:  # only where each will listen, if that is here: another program may have the port on another address
        places = [(a, p) for a, p in zip(listen.binds, (mqtt_port, api_port), strict=True)
                  if a == "0.0.0.0" or host.own_address(a)]
    busy = [(a, p) for a, p in places if not host.port_free(a, p)]
    data = {"api_port": api_port, "mqtt_port": mqtt_port, "busy": sorted({p for _, p in busy})}
    if not busy:
        return Result("ports", "pass", data=data)
    ours = own_ports(host, eng[0], cfg.project) if eng else set()  # of a start that was cut off
    others = {p for a, p in busy if not ours & {(every, p) for every in (a, "0.0.0.0", "::")}}
    if eng and (not others or stack_running(host, eng[0], cfg.project)):
        return Result("ports", "warn", data=data)
    return Result("ports", "fail", ", ".join(str(p) for p in sorted(others)), data)


def nearest_existing(p: Path) -> Path:
    p = p.absolute()
    while not p.exists() and p.parent != p:
        p = p.parent
    return p


def disk_checks(host: Host, cfg: Config, on) -> list[Result]:
    out = []
    spot = nearest_existing(cfg.secrets_dir)
    if on("disk"):
        free = host.free_bytes(spot)
        status = "fail" if free is None or free < GIB // 2 else "warn" if free < 2 * GIB else "pass"
        out.append(Result("disk", status, data={"free_mb": None if free is None else free // (1024 * 1024)}))
    if on("storage_path"):
        ok = host.writable(spot) and host.writable(nearest_existing(cfg.env_path.parent))
        out.append(Result("storage_path", "pass" if ok else "fail", str(spot)))
    return out


def ntp_check(host: Host) -> Result:
    got = host.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"])
    if not got or got[0] != 0 or got[1].strip() not in ("yes", "no"):
        return Result("ntp", "not_checked")
    return Result("ntp", "pass" if got[1].strip() == "yes" else "warn")


def lan_check(host: Host, cfg: Config, listen: Listen) -> Result:
    lan = listen.address
    offline = {} if listen.lan else {"no_default_route": True}
    bad = [h for h in cfg.hosts if not HOST_RE.match(h)]
    if bad:
        return Result("lan_address", "fail")
    if cfg.bind is not None and not (usable(cfg.bind) and host.own_address(cfg.bind)):
        return Result("lan_address", "fail", cfg.bind, {"address": None, "private": None} | offline, "bad_bind")
    if listen.source == "none":
        other = [h for h in cfg.hosts if usable(h) and h != LOOPBACK]
        return Result("lan_address", "fail", f"not an address of this machine: {', '.join(other)}" if other else "",
                      {"address": None, "private": None} | offline, "no_address")
    names = wanted_names(cfg, *listen.served)
    data = {"address": lan, "private": None} | offline
    status = "pass"
    if lan is None:
        status = "warn"
    else:
        data["private"] = ipaddress.ip_address(lan).is_private
        if not data["private"]:
            status = "warn"
    for crt in ("broker.crt", "api.crt"):  # an existing certificate is never replaced, so say if it misses a name
        have = cert_names(host, cfg.secrets_dir / crt) if (cfg.secrets_dir / crt).exists() else None
        if have is not None and not set(names) <= have:
            status = "warn"
            data["certificate_missing_name"] = True
    now = host.now()
    for crt in ("ca.crt", "broker.crt", "api.crt"):  # a kept certificate is not replaced either when it has run out
        ends = cert_ends(host, cfg.secrets_dir / crt) if (cfg.secrets_dir / crt).exists() else None
        if ends is None:
            continue
        left = (ends - now).total_seconds()
        if left <= 0:
            status = "warn"
            data["certificate_expired"] = True
        elif left <= EXPIRY_WARN_DAYS * 86400:
            status = "warn"
            data["certificate_expiring"] = True
    case = None
    public = not_allowed(cfg, *listen.need_consent)
    if public:
        data["needs_allow_public_bind"] = True
    gone = sorted({a for a in listen.binds if usable(a) and not host.own_address(a)})
    if listen.source == "file" and cfg.bind is not None and set(listen.binds) != {cfg.bind}:
        case = "bind_not_used"
    elif listen.source == "file" and gone:
        case = "address_gone"
    elif public:
        case = "needs_flag"
    elif status == "pass" and listen.binds[:1] == (LOOPBACK,):  # a certificate that has to be replaced is said first
        case = "only_here" if lan == LOOPBACK else "broker_only_here"
    return Result("lan_address", "warn" if case else status, ", ".join(names or ([lan] if lan else []))
                  + ("; a certificate lacks one of these names (certificate_missing_name)"
                     if "certificate_missing_name" in data else "")
                  + (f"; not an address of this machine: {', '.join(gone)}" if gone else "")
                  + (f"; needs --allow-public-bind: {public}" if public else ""), data, case)


def image_check(host: Host, cfg: Config, eng: tuple[str, list[str]] | None) -> Result:
    """Whether the image that init would start was built from this source folder."""
    try:
        image = image_of(read_env(cfg.env_path) if cfg.env_path.exists() else {})
    except (OSError, ValueError):
        image = IMAGE
    if not eng:
        return Result("server_image", "not_checked")
    state, _ = startable(host, eng[0], image)
    if state in ("gone", "unclear"):  # an engine that refuses us is no missing image
        known = image == IMAGE and state == "gone"
        return Result("server_image", "pass" if known else "not_checked", "no image yet" if known else "")
    try:
        has, source = image_version(host, eng[0], image), source_version(host, cfg.root)
    except OSError:  # no source tree
        return Result("server_image", "not_checked")
    if has == source:
        return Result("server_image", "pass", source)
    # a build with uncommitted changes carries the time after the commit, so two of one commit cannot be told apart
    _, commit, *_ = source.split("-")
    unsure = commit == "nogit" or has is not None and has.split("-")[1:2] in ([commit], ["nogit"])
    return Result("server_image", "not_checked" if unsure else "warn",
                  f"{image} says {has or 'nothing about its source'}, this folder is {source}")


def camera_checks(host: Host, cfg: Config, on) -> list[Result]:
    out = []
    if cfg.camera is None:
        if on("camera_device"):
            out.append(Result("camera_device", "not_checked"))
        if on("camera_fps"):
            out.append(Result("camera_fps", "not_checked"))
        return out
    present = host.is_char_device(cfg.camera)
    if on("camera_device"):
        out.append(Result("camera_device", "pass" if present else "fail", cfg.camera))
    if on("camera_fps"):
        if not present:
            out.append(Result("camera_fps", "not_checked"))
        else:
            fps = host.probe_fps(cfg.camera, 10)
            if fps is None:
                out.append(Result("camera_fps", "not_checked"))
            else:
                status = "pass" if fps >= 5 else "warn" if fps >= 1 else "fail"
                out.append(Result("camera_fps", status, f"{fps:.1f} frames per second", {"fps": round(fps, 1)}))
    return out


def node_check(cfg: Config) -> Result:
    if not cfg.nodes:
        return Result("node_conflict", "not_checked")
    node = cfg.nodes[0]
    if not init_secrets.NODE_RE.match(node) or node in ("core", "homeassistant", "state"):
        return Result("node_conflict", "fail")
    if secrets_state(cfg.secrets_dir) == "none" and not cfg.core_db:
        return Result("node_conflict", "not_checked")
    ids, read = used_node_ids(cfg)
    if node in ids:
        return Result("node_conflict", "warn", node)
    return Result("node_conflict", "pass" if read else "not_checked", node)


# ---------------------------------------------------------------- output

def render(results: list[Result], out, next_step: str) -> None:
    out.write("SignalWeave preflight (reads and probes only; nothing is changed or sent)\n")
    for r in results:
        label = r.status.replace("_", " ").upper()
        line = f"  {label:<12} {r.id:<17} {r.text}"
        out.write(line + (f" [{r.detail}]" if r.detail else "") + "\n")
        if r.status in ("warn", "fail") and r.fix:
            out.write(f"  {'':<12} {'':<17} Fix: {r.fix}\n")
    out.write(f"\nNext: {next_step}\n")


def to_json(results: list[Result], error: str | None = None) -> str:
    """`error`: why no check was made, a fixed sentence. Only then is the key there."""
    counts = {s: sum(r.status == s for r in results) for s in STATUSES}
    return json.dumps({"schema": SCHEMA, "ok": counts["fail"] == 0 and error is None, "counts": counts,
                       "checks": [r.as_json() for r in results]} | ({"error": error} if error else {}), indent=1)


def next_step_for(results: list[Result], check_only: bool) -> str:
    for r in results:
        if r.status == "fail":
            return r.fix or "fix the failed check and run this again."
    return ("run `python3 scripts/signalweave_init.py` to set the server up." if check_only
            else "open the dashboard address above.")


# ---------------------------------------------------------------- init (changes things)

def timezone_known(name: str) -> bool:
    return name in available_timezones() - {"localtime", "posixrules", "Factory"}  # names of files, not of places


def image_of(env: dict[str, str]) -> str:
    """The image the settings file names (`server_upkeep.py upgrade` writes it), else the one init builds."""
    return env.get("SW_IMAGE") or IMAGE


def base_version(pyproject: str) -> str:
    got = re.search(r'^version = "([0-9A-Za-z.]{1,20})"$', pyproject, re.M)
    return got.group(1) if got else "0"


def source_version(host: Host, root: Path = ROOT) -> str:
    """What the image built from this source tree calls itself: the version in pyproject.toml with the commit. A tree
    with changes that are not committed, or without git, gets the time, so that no two such builds share a name."""
    base = base_version((root / "pyproject.toml").read_text())
    head = host.run(["git", "-C", str(root), "rev-parse", "--short=12", "HEAD"])
    dirty = host.run(["git", "-C", str(root), "status", "--porcelain", "--", "packages", "apps", "adapters",
                      "simulations", "infrastructure/docker", "scripts/core_snapshot.py", ".dockerignore",
                      "pyproject.toml"], env={"GIT_OPTIONAL_LOCKS": "0"})  # or git may write to its index
    commit = head[1].strip() if head and head[0] == 0 else ""
    if not re.fullmatch(r"[0-9a-f]{12,40}", commit):
        commit = "nogit"
    elif dirty and dirty[0] == 0 and not dirty[1].strip():
        return f"{base}-{commit}"
    return f"{base}-{commit}-{host.now():%Y%m%dT%H%M%S}"


def image_knows_timezone(host: Host, engine: str, name: str, image: str = IMAGE) -> bool:
    """Ask the image itself: core and the API stop at their start with a zone that their own files lack, and the lists
    of two systems differ (Debian moved old names such as US/Eastern to a package that the image does not have)."""
    got = host.run([engine, "run", "--rm", "--network", "none", image, "python", "-c",
                    "import sys,zoneinfo;zoneinfo.ZoneInfo(sys.argv[1]);print('known')", name], timeout=60)
    return bool(got and got[0] == 0 and got[1].strip().endswith("known"))


def set_env_timezone(path: Path, name: str) -> bool:
    """Change only the time zone in an existing settings file. True if the file changed."""
    return set_env_value(path, "SW_TIMEZONE", name)


def set_env_value(path: Path, key: str, value: str | None) -> bool:
    return set_env_values(path, {key: value})


def set_env_values(path: Path, values: dict[str, str | None]) -> bool:
    """Change only these settings in an existing settings file, all at once (None takes one out). True if the file
    changed."""
    text = path.read_text(errors="surrogateescape")  # however the other lines are written: a failed upgrade needs this
    there = pairs(text)
    if not (values := {k: v for k, v in values.items() if there.get(k) != v}):
        return False
    lines = [ln for ln in text.removesuffix("\n").split("\n") if not ln.startswith(tuple(f"{k}=" for k in values))]
    new = "\n".join(lines + [f"{k}={v}" for k, v in values.items() if v is not None]) + "\n"
    init_secrets.replace(path, new.encode(errors="surrogateescape"), 0o600)
    return True


def write_env(cfg: Config, lan: str | None, replace: bool = False) -> str:
    """Non-secret compose settings. An existing file is kept as it is, unless `replace` (a certificate reissue, so the
    binds follow the new names). Returns created | kept | differs | rewritten."""
    path = cfg.env_path
    names = wanted_names(cfg, lan)
    bind = lan or LOOPBACK
    lines = {"SW_SECRETS": str(cfg.secrets_dir.absolute()), "SW_MQTT_BIND": bind, "SW_API_BIND": bind,
             "SW_MQTT_PORT": str(cfg.mqtt_port), "SW_API_PORT": str(cfg.api_port),
             "SW_HOSTNAME": ",".join(names) if names else "localhost"}
    kept = read_env(path) if path.exists() else {}
    # last, in the order they have: without the lines the compose file says UTC, signalweave:local and its own limits.
    # An upgraded server must not fall back to its old image here, nor lose a setting that a person added.
    optional = {k: v for k, v in kept.items() if k not in lines}
    if cfg.timezone:
        optional["SW_TIMEZONE"] = cfg.timezone
    optional |= cfg.pins
    if cfg.bind == bind and (replace or not kept):
        optional[CHOSEN] = bind
    elif optional.get(CHOSEN) != bind:  # the server moves away from it
        optional.pop(CHOSEN, None)
    lines |= optional
    text = "# Written by scripts/signalweave_init.py. Holds no secret. Use: podman-compose --env-file <this file> ...\n"
    text += "".join(f"{k}={v}\n" for k, v in lines.items())
    there = path.exists()
    if not there or replace and path.read_text() != text:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            init_secrets.replace(path, text.encode(), 0o600, new=not replace)
            return "rewritten" if there else "created"
        except FileExistsError:  # another run made it meanwhile
            pass
    return "kept" if path.read_text() == text else "differs"


@dataclass(frozen=True)
class Odd:
    """A line of the settings file that compose may read otherwise than `pairs`."""
    line: int
    name: str | None    # the SW_ name that it sets for compose
    opens: bool         # a quote is not closed in this line, so compose can take the following ones as part of it
    mark: bool = False  # it begins with a byte order mark, which an editor does not show


RENAME = ("If the directory itself has such a name: stop the server, rename the directory, write the new path behind "
          "SW_SECRETS= (and SW_COMMAND_KEY=, if it is there) in the settings file, and run signalweave_init.py with "
          "the new path as --secrets.")
NO_PLACE = ("The path of the secrets directory cannot be written into the settings file so that compose reads it (a "
            "line break, ${, or a space before # or at the end). Give another with --secrets. Nothing was changed.")


NOT_TEXT = "is not UTF-8 text, so it cannot be read. If an editor saved it as UTF-16, save it as UTF-8 without BOM."


class Unclear(ValueError):
    """Lines of the settings file that compose may read otherwise than these scripts."""

    def __init__(self, odd: list[Odd]):
        many, marked = len(odd) > 1, [str(o.line) for o in odd if o.mark]
        super().__init__(
            f"Line{'s' * many} {', '.join(str(o.line) for o in odd)} of the settings file {'are' if many else 'is'} "
            "not written plainly, and compose could read it otherwise than this program. Write it as NAME=value: no "
            "space at the start or around the =, no export, no quotes, no ${...} and no comment behind the value."
            + (f" Line{'s' * (len(marked) > 1)} {', '.join(marked)} begin{'s' * (len(marked) == 1)} with a byte order "
               "mark, which editors do not show: save the file as UTF-8 without BOM, or delete the whole line and type "
               "it again." if marked else "")
            + (f" {RENAME}" if any(o.name == "SW_SECRETS" for o in odd) else ""))
        self.odd = odd


# one statement of python-dotenv, with which podman-compose reads the file for a person who starts the server by hand:
# the name, and what follows the = if there is one. A line that does not match, such as a comment, has no effect there.
STATEMENT = re.compile(r"""\s*(?:export\s+)?(?:'([^']+)'|([^=#\s'][^=#\s]*))\s*(?:=(\s*)(.*)|\#.*)?""", re.S)
QUOTED = re.compile(r"""(['"])((?:\\\1|(?!\1).)*)(?<!\\)\1(.*)""", re.S)
OPEN_NAME = re.compile(r"\s*(?:export\s+)?'[^']*")


@dataclass(frozen=True)
class Statement:
    """What compose makes of one line: a setting, or a name without a value, or nothing."""
    name: str | None = None
    sets: bool = False
    value: str | None = None    # None too if it cannot be told from this line
    opens: bool = False


def statement(line: str) -> Statement:
    if not line.startswith("\ufeff"):
        return unmarked(line)
    # a byte order mark, as some editors write: old versions of python-dotenv take it for a part of the name, newer ones
    # pass over it at the start of the file. So the value is not known, and a quote is open if either leaves it open
    old, new = unmarked(line), unmarked(line[1:])
    return Statement(new.name if new.sets else None, new.sets, opens=old.opens or new.opens)


def unmarked(line: str) -> Statement:
    if not (m := STATEMENT.fullmatch(line)):
        return Statement(opens=bool(OPEN_NAME.fullmatch(line)))
    name, value = m[1] or m[2], m[4]
    if value is None:
        return Statement(name)
    if m[3] and value.startswith("#"):  # the value, or a comment: that too depends on the version
        return Statement(name, True)
    if value.startswith(("'", '"')):
        if not (q := QUOTED.fullmatch(value)):
            return Statement(name, True, opens=True)
        if not re.fullmatch(r"\s*(#.*)?", q[3], re.S):
            # python-dotenv from 1.2.3 on can end the quote at another place, and then it is a setting
            return Statement(name, True) if "\\" in q[2] else Statement()
        return Statement(name, True, None if re.search(r"\\|\$\{", q[2]) else q[2])
    value = re.sub(r"\s+#.*", "", value, flags=re.S).rstrip()
    return Statement(name, True, None if "${" in value else value)


def odd_lines(text: str) -> list[Odd]:
    """The lines that compose and these scripts may read otherwise, and that matter to one of them. They are named and
    not interpreted. What both pass over is not odd, and of a doubled name both take the last."""
    odd, seen = [], set()
    for n, line in enumerate(text.split("\n"), 1):
        got, (key, equals, ours) = statement(line), line.partition("=")
        known = bool(equals and re.fullmatch(r"SW_\w+", key))
        name = got.name if got.name and re.fullmatch(r"SW_\w+", got.name) else key if known else None
        if name and not got.sets and not known:  # a name alone does nothing, unless it takes back the value from above
            same = name not in seen
        elif name == "SW_COMMAND_KEY" and known and got.value and ours[1:-1] == got.value and ours[0] in "'\"":
            same = True  # that path is used without its quotes, here and by compose
        else:
            same = name is None or known and ours == got.value
        if got.sets:
            seen.add(name)
        if got.opens or not same:
            odd.append(Odd(n, name, got.opens, line.startswith("\ufeff")))
    return odd


def by_compose(text: str) -> dict[str, str | None]:
    """The SW_ settings as compose reads them; None where that cannot be told, "" where it takes its own default. Only
    to warn by: nothing is run with it."""
    got = {}
    for line in text.split("\n"):
        s = statement(line)
        if s.name and re.fullmatch(r"SW_\w+", s.name) and (s.sets or s.name in got):
            got[s.name] = s.value if s.sets else ""
    return got


def fits(path: Path) -> bool:
    """Whether a settings file can name this path: NO_PLACE if not."""
    return not re.search(r"[\r\n]", str(path)) and not odd_lines(f"SW_SECRETS={path}")


def pairs(text: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in text.split("\n") if "=" in line and not line.startswith("#"))


def read_env(path: Path) -> dict[str, str]:
    """The settings, as compose reads them too, or Unclear."""
    text = path.read_text()
    if odd := odd_lines(text):
        raise Unclear(odd)
    return pairs(text)


def is_address(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def kept_ports(path: Path) -> dict[str, int]:
    """The usable ports in an existing settings file. A reissue writes that file anew and must not move the server."""
    env = pairs(path.read_text()) if path.exists() else {}  # the caller has looked at how it is written
    return {k: int(env[k]) for k in ("SW_API_PORT", "SW_MQTT_PORT")
            if re.fullmatch(r"[0-9]{1,5}", env.get(k, "")) and 1 <= int(env[k]) <= 65535}


def not_used(root: Path, env: dict[str, str], path: Path) -> str:
    """A line for settings of compose that the shell or a file .env has, and the settings file has not or otherwise."""
    dotenv = root / ".env"
    try:
        given = pairs(dotenv.read_text()) | os.environ if dotenv.is_file() else dict(os.environ)
    except (OSError, UnicodeDecodeError):  # none, or not ours to read: it is not used in any case
        given = dict(os.environ)
    known = re.findall(r"\$\{(SW_\w+)", (root / "compose.secure.yml").read_text())
    names = sorted({k for k in known if k in given and given[k] != env.get(k)})
    return "" if not names else (f"  Not used: {', '.join(names)}, set in this shell or in {dotenv}. Only {path} "
                                 "counts: what is meant has to be in it.\n")


def compose(host: Host, eng: tuple[str, list[str]], cfg: Config, *args: str, env: dict[str, str]):
    # with --env-file, the file .env in the source tree is not read
    cmd = [*eng[1], "--env-file", os.devnull, "-p", cfg.project, "-f", str(cfg.root / "compose.secure.yml"),
           "--profile", cfg.profile, *args]
    return host.run(cmd, timeout=1800, env=env, cwd=cfg.root)


def wait_api(host: Host, eng: str, project: str, tries: int = 60) -> str | None:
    for _ in range(tries):
        cid = container_id(host, eng, "api", project)
        if cid:
            got = host.run([eng, "inspect", "-f", "{{.State.Health.Status}}", cid])
            if got and got[0] == 0 and got[1].strip() == "healthy":
                return cid
        host.sleep(2)
    return None


def admin_count(host: Host, eng: str, cid: str) -> int | None:
    code = ("import sqlite3;print(sqlite3.connect('/data/auth.db').execute("
            "\"select count(*) from users where name='admin' or role='admin'\").fetchone()[0])")
    got = host.run([eng, "exec", cid, "python", "-c", code])
    if not got or got[0] != 0:
        return None
    try:
        return int(got[1].strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None


def set_admin(host: Host, eng: str, cid: str, password: str) -> bool:
    """The password goes in on standard input; the command line holds no secret."""
    got = host.run([eng, "exec", "-i", cid, "python", "-m", "signalweave_api.users", "add", ADMIN, "--role", "admin"],
                   input=password + "\n", timeout=60)
    return bool(got and got[0] == 0)


def second_step(host: Host, eng: str, cid: str) -> bool | None:
    """Whether the first admin has a second step at sign-in. None if the version that runs does not say."""
    got = host.run([eng, "exec", cid, "python", "-m", "signalweave_api.users", "second-steps"], timeout=60)
    if not got or got[0] != 0:
        return None
    return any(re.fullmatch(rf"on +\S+ +{ADMIN}", line) for line in got[1].splitlines())


def reset_second_step(host: Host, eng: str, cid: str) -> tuple[bool, str]:
    """The same command as for any other account. Works without a terminal: it has no secret to show."""
    if (has := second_step(host, eng, cid)) is None:
        return False, "could not be looked at; nothing was changed. Is the server older than this source tree?"
    if not has:
        return True, "there is none; nothing was changed"
    got = host.run([eng, "exec", cid, "python", "-m", "signalweave_api.users", "second-step-off", ADMIN], timeout=60)
    if got and got[0] == 0:
        return True, "turned off; sign in with the password and set it up again"
    return False, "could not be turned off. Is the disk full? See docs/DEPLOYMENT.md, \"Lost phone\""


def set_retention(host: Host, eng: str, cid: str, days: dict[str, int]) -> str:
    """Set retention days in the running core's database (the same call the dashboard's admin makes). Days only; no
    secret. Returns unchanged | changed | failed."""
    code = ("import json,sys;from datetime import datetime,timezone;from signalweave_core.service import CoreService;"
            "d=json.loads(sys.argv[1]);c=CoreService('/data/core.db',backfill=False);"
            "same=all(c.retention.days.get(k)==v for k,v in d.items());"
            "same or c.set_retention(d,datetime.now(timezone.utc),'init');c.close();"
            "print('unchanged' if same else 'changed')")
    got = host.run([eng, "exec", cid, "python", "-c", code, json.dumps(days, sort_keys=True)], timeout=60)
    if not got or got[0] != 0 or not got[1].strip():
        return "failed"
    last = got[1].strip().splitlines()[-1]
    return last if last in ("unchanged", "changed") else "failed"


def broker_pin(root: Path) -> tuple[str, str]:
    """The broker that this source uses: its reference, and the id of that image for amd64."""
    pin = re.search(r"SW_BROKER_IMAGE:-(\S+@(sha256:[0-9a-f]{64}))\}", (root / "compose.secure.yml").read_text())
    ids = (root / "infrastructure/docker/broker-images.txt").read_text()
    if not pin or not (known := re.search(rf"^{pin[2]} amd64 ([0-9a-f]{{64}})$", ids, re.M)):
        raise ValueError("this folder does not say which broker image it uses (compose.secure.yml, broker-images.txt)")
    return pin[1], known[1]


def startable(host: Host, engine: str, image: str) -> tuple[str, str]:
    """Whether a server may be started from this server image under this name, and why not. For init, upgrade, rollback
    and restore, before anything is stopped or written.

    fits     it is there, and is what its name says, if that says a version or the begin of an id
    other    it is there, but is another one than its name says. A server without a bundle may have that
    gone     the engine says that there is none: only then may one be built
    unclear  the engine gave no clear answer, so nothing may be built, named or started"""
    try:
        found = image_id(host, engine, image)
        if not found:
            return "gone", f"the server image {image} is not on this machine"
        version, kept = VERSION_TAG.fullmatch(image), KEPT_TAG.fullmatch(image)
        if version and image_version(host, engine, image, sure=True) != version[1] or kept and found[:12] != kept[1]:
            return "other", f"the server image {image} is another one than its name says"
    except NoAnswer as exc:
        return "unclear", str(exc).rstrip(".")
    return "fits", ""


def unusable(host: Host, engine: str, env: dict[str, str], root: Path) -> list[str]:
    """Why a server from a bundle must not be started with its broker: that image is gone, or is another one than the
    source says. To be asked before every start, as `startable`: compose stops what runs before it finds out."""
    if env.get(PULL_KEY) != "never" and not env.get(BROKER_KEY):
        return []
    faults = []
    try:
        pinned, wanted = broker_pin(root)
        broker = env.get(BROKER_KEY) or pinned
        found = image_id(host, engine, broker)
        if not found:
            faults.append(f"the broker's image {broker} is not on this machine")
        elif found != wanted and broker != pinned:
            version = VERSION_TAG.fullmatch(image_of(env))
            commit = version[1].split("-")[1] if version else "nogit"
            faults.append(f"the broker's image {broker} is not the one that this folder names. If the folder was "
                          "updated for a newer bundle: python3 scripts/server_upkeep.py upgrade --bundle DIR. Else the "
                          "way without internet is to put it back on the version that this server runs"
                          + (f" (git checkout {commit})" if commit != "nogit" else ""))
    except NoAnswer:
        raise
    except ValueError as exc:
        faults.append(str(exc))
    return faults


def commit_of(host: Host, engine: str, env: dict[str, str]) -> str:
    """That the server image of these settings was built from, "" if it does not say."""
    found = re.fullmatch(r"[0-9A-Za-z.]+-([0-9a-f]{12,40})(?:-\w+)?", image_version(host, engine, image_of(env)) or "")
    return found[1] if found else ""


def moved_folder(host: Host, engine: str, cfg: Config, env: dict[str, str]) -> str:
    """After a start that failed: whether that is because the folder is on another version than the server, and names a
    broker that could not be downloaded."""
    commit = commit_of(host, engine, env)
    try:
        if env.get(BROKER_KEY) or not commit or commit in source_version(host, cfg.root) or image_id(
                host, engine, pinned := broker_pin(cfg.root)[0]):
            return ""
    except (ValueError, OSError):
        return ""
    return (f"This folder is on another version than the server, and the broker that it names, {pinned}, is not on "
            f"this machine: it could not be downloaded. In the source tree: git checkout {commit}, then run this "
            "again. After that, git checkout - and the upgrade (without internet: server_upkeep.py upgrade "
            "--bundle).\n")


def left_broker(host: Host, engine: str, cfg: Config, env: dict[str, str]) -> str:
    """Why a start would take the server down, after going back from an upgrade from a bundle: the settings name no
    broker, that of this folder is not here, and another one ran. Only such an upgrade gives a broker the name that is
    looked for, so other servers go on as ever, and so does one of which podman says nothing clear."""
    if engine != "podman" or env.get(BROKER_KEY) or env.get(PULL_KEY) == "never":
        return ""
    try:
        got = host.run([engine, "ps", "-a", "--filter", f"label=com.docker.compose.project={cfg.project}", "--format",
                        "json"])
        rows = json.loads(got[1] or "null") or [] if got and got[0] == 0 else []
        ran = next((r["ImageID"].removeprefix("sha256:") for r in rows
                    if (r.get("Labels") or {}).get("com.docker.compose.service") == "mqtt"), "")
        name = f"localhost/signalweave-broker:{ran[:12]}"
        if not ran or image_id(host, engine, name) != ran or image_id(host, engine, broker_pin(cfg.root)[0]):
            return ""
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        return ""
    commit = commit_of(host, engine, env)
    return (f"  the broker that a start would take is not on this machine: this folder names another one than the one "
            f"that ran, {name}. Nothing was changed. Put the folder back on the version of this server"
            + (f" (git checkout {commit})" if commit else "") + ", then run this again. Or, with internet, run this "
            "with --online: that downloads the broker of this folder first.\n")


def fetch_image(host: Host, engine: str, reference: str) -> bool:
    got = host.run([engine, "pull", reference], timeout=1800)
    return bool(got and got[0] == 0)


def load_images(host: Host, cfg: Config, out) -> bool:
    """The images of the checked bundle into podman, each under the name that the settings file gets. They have no name
    in what podman gets, so loading takes none away: `copy_image` writes that, and checks that it is the id's."""
    import offline_bundle  # which imports this file
    try:
        for path, ident, name in cfg.load:
            if image_id(host, "podman", ident) != ident:
                out.write(f"  loading {path.name}...\n")
                got = host.feed(["podman", "load", "-q"], functools.partial(offline_bundle.copy_image, path, ident))
                if not got or got[0] or image_id(host, "podman", ident) != ident:
                    said = [line.strip() for line in got[1].splitlines() if line.strip()] if got else []
                    # podman tries every format that it knows, and complains about each
                    said = [line for line in said if "docker-archive:" in line][:1] or said[-1:]
                    ended = ("podman could not be started" if not got else f"podman was ended by signal {-got[0]}"
                             if got[0] < 0 else f"podman ended with status {got[0]}")
                    raise ValueError(f"{path.name} could not be loaded, or holds another image than it did when it was "
                                     f"checked ({': '.join([ended, *said])}).")
            if image_id(host, "podman", name) is None:  # taken by another one since the check: it keeps its name
                host.run(["podman", "tag", ident, name])
            if image_id(host, "podman", name) != ident:
                raise ValueError(f"the image could not be named {name}.")
    except ValueError as exc:
        out.write(f"  {exc} No secrets, settings or containers were made. Run this again.\n")
        return False
    return True


def regain(engine: str, image: str) -> str:
    """How to get back an image that the settings name: exactly that one. Another one could be of an older version, and
    that must not get the data."""
    built = BUILT_TAG.fullmatch(image)
    copy = f"Get {image} back: load it from a copy ({engine} load)"
    if not built or built[2] == "nogit":
        return f"{copy}. Then run this again."
    return (f"{copy}, or, with internet, build it from its commit with the line below. Then run this again.\n"
            f"    python3 scripts/offline_bundle.py image {image}")


def image_trouble(host: Host, engine: str, cfg: Config, env: dict[str, str], outcome: str,
                  bundled: bool) -> tuple[str | None, bool]:
    """(why the images of these settings cannot be started, whether the server image is to be built first). Only the one
    that init builds may be missing, and nothing may be if the server does not download. `bundled`: it came from a
    bundle, also if --online has just taken that out of `env`."""
    image, never = image_of(env), env.get(PULL_KEY) == "never"
    state, why = startable(host, engine, image)
    try:
        faults = unusable(host, engine, env, cfg.root)
    except NoAnswer as exc:
        state, why, faults = "unclear", str(exc).rstrip("."), []
    if state == "unclear":
        return (f"  {why}; {outcome}, and nothing was built. See what {engine} image ls says, and repair that. Then "
                "run this again.\n"), False
    # an image that somebody chose since, or that an upgrade brought, is not in the bundle
    chosen = "" if state == "fits" else (
        f" Is {image} not the image of that bundle? Then that does not help, and do not write another one into "
        f"{cfg.env_path}: an older server must not get the data of a newer one. {regain(engine, image)}")
    if state == "other" and bundled or state == "gone" and never:
        faults.append(why)
    if faults:
        return (f"  {'; '.join(faults)}. This server was installed from a bundle, so nothing is "
                f"downloaded; {outcome}. Run this again with --bundle and the same bundle"
                + (", or, with internet, with --online" if state == "fits" else "") + f".{chosen}\n"), False
    if state == "gone":
        return (None, True) if image == IMAGE else (
            f"  the image {image}, which {cfg.env_path} names, is gone; {outcome}. {regain(engine, image)}\n",
            False)
    if cfg.timezone and not image_knows_timezone(host, engine, cfg.timezone, image):
        return (f"  the server image does not know the time zone {cfg.timezone}; {outcome}. "
                "Use its current name, such as America/New_York for US/Eastern.\n"), False
    return None, False


RESTART_DUE = ".broker-restart"  # in the secrets directory while the running broker may not know every account


def logins(secrets_dir: Path) -> list[bytes | None]:
    """What the broker reads only when it starts: who may sign in, and to what."""
    return [p.read_bytes() if (p := secrets_dir / name).is_file() else None for name in ("passwd", "acl")]


def not_allowed(cfg: Config, *binds: str) -> str:
    """Those of the addresses that need --allow-public-bind, if it was not given."""
    return "" if cfg.allow_public_bind else ", ".join(sorted(filter(is_public, set(binds))))


def how_to_allow(host: Host, cfg: Config, listen: Listen) -> str:
    """What to do if a public address is meant. The flag alone would start a server whose certificates nobody accepts,
    if they do not carry an address that is served."""
    lacks: set[str] = set()
    for crt in ("broker.crt", "api.crt"):
        if not cfg.reissue and (cfg.secrets_dir / crt).exists():
            lacks |= set(listen.served) - (cert_names(host, cfg.secrets_dir / crt) or set())
    if not lacks:
        return "Use a private address, or add --allow-public-bind if that is meant."
    addr = listen.served[0] if len(set(listen.binds)) == 1 and usable(listen.binds[0]) else "ADDRESS"
    return (f"The certificates do not carry {', '.join(sorted(lacks))}, so nothing could connect there. If it is "
            f"meant, run this with --bind {addr} --reissue-certs --allow-public-bind; else with --bind, a private "
            "address and --reissue-certs.")


def init(host: Host, cfg: Config, out, *, start: bool, reset_admin: bool, reissue: bool,
         rebuild: bool = False, reset_step: bool = False, online: bool = False) -> int:
    if os.path.lexists(cfg.env_path) and not cfg.env_path.is_file():
        out.write(f"{cfg.env_path} is there, but it is not a file, or it is a link to one that is gone. Remove it, or "
                  "give another path with --env-file. Nothing was changed.\n")
        return 1
    cfg = dataclass_replace(cfg, reissue=reissue)
    results = preflight(host, cfg, want=set(CHECK_IDS) - {"camera_device", "camera_fps", "node_conflict"}
                        - (set() if cfg.bundle else {"bundle"})
                        | ({"camera_device", "camera_fps"} if cfg.camera else set()))
    blocking = [r for r in results if r.status == "fail" and not (r.id in ("runtime",) and not start)]
    if not start:
        blocking = [r for r in blocking if r.id not in ("ports",)]
    render(results, out, next_step_for(blocking, False) if blocking else "continuing.")
    if blocking:
        return 1
    listen = listen_on(host, cfg)
    lan = listen.address
    if listen.source == "none":  # the network went away since the preflight
        out.write(f"\n{CASES['lan_address', 'no_address'][0]} The server was not changed.\n")
        return 1
    if public := not_allowed(cfg, *listen.need_consent):
        out.write(f"\nThe LAN address {public} is not a private one. Init would bind the broker and the dashboard to "
                  f"it, open to whoever can reach it.\n{how_to_allow(host, cfg, listen)}\n")
        return 1
    if any(node_check(dataclass_replace(cfg, nodes=[n])).status == "fail" for n in cfg.nodes):
        out.write(f"\n{' '.join(MESSAGES['node_conflict']['fail'])} Nothing was changed.\n")
        return 1
    show_credential = bool(getattr(out, "isatty", lambda: False)())
    eng = engine_of(host)
    nodes = list(cfg.nodes) or (["node-a"] if cfg.profile == "full" else [])
    covered = covered_names(host, cfg) if reissue else []  # read before the old certificates are removed
    cfg = dataclass_replace(cfg, kept_hosts=still_wanted(host, cfg, covered))
    names = wanted_names(cfg, *listen.served)

    out.write("\nCreating what is missing (nothing that exists is replaced):\n")
    before = secrets_state(cfg.secrets_dir)
    kept = read_env(cfg.env_path) if cfg.env_path.exists() else {}
    image, local = image_of(kept), {k: None for k in (BROKER_KEY, PULL_KEY) if k in kept}
    bundled = bool(cfg.load) or kept.get(PULL_KEY) == "never"
    if rebuild and kept.get(PULL_KEY) == "never":
        out.write("  --rebuild downloads, and this server was installed from a bundle. With internet, run this with "
                  "--online first. Nothing was changed.\n")
        return 1
    if online:
        kept = {k: v for k, v in kept.items() if k not in local}
    if rebuild and eng and (image != IMAGE or in_use(host, eng[0], cfg.project)):
        out.write("  --rebuild is for a first install. This server has data: python3 scripts/server_upkeep.py upgrade "
                  "builds the new version, and makes a backup first. Nothing was changed.\n")
        return 1
    if cfg.load:
        if not load_images(host, cfg, out):
            return 1
        kept |= cfg.pins
    left = ""
    if start and eng and not rebuild:
        trouble, _ = image_trouble(host, eng[0], cfg, kept, "nothing was changed" if not cfg.load else
                                   "the images were loaded, nothing else was changed", bundled)
        left = left_broker(host, eng[0], cfg, kept)
        if trouble or left and not online:
            out.write(trouble or left)
            return 1
    if online and (local or left):
        out.write("  downloading the broker's image...\n")
        if not eng or not fetch_image(host, eng[0], broker_pin(cfg.root)[0]):  # else compose would stop what runs first
            out.write("  it could not be downloaded, so this server stays as it was: nothing was changed.\n")
            return 1
        set_env_values(cfg.env_path, local)
        out.write("  this server may download again: an update builds its image with internet.\n")
    if reissue:
        for n in ("broker.crt", "broker.key", "api.crt", "api.key"):
            (cfg.secrets_dir / n).unlink(missing_ok=True)
    known, due = logins(cfg.secrets_dir), cfg.secrets_dir / RESTART_DUE
    fresh = [n for n in nodes if not (cfg.secrets_dir / f"{n}.password").exists()]
    waits = due.exists()  # an earlier run was cut off, or the broker did not restart
    if before != "none" and not waits:
        due.touch(0o600)
    init_secrets.init(cfg.secrets_dir, nodes, names)
    if before != "none" and not waits and logins(cfg.secrets_dir) == known:
        due.unlink()
    did = {"none": "created", "partial": "completed", "complete": "kept"}[before]
    if reissue and before != "none":
        did = "certificates reissued, secrets kept"
    out.write(f"  secrets and certificates: {did}\n")
    if lost := [n for n in covered if n not in names]:
        out.write(f"  no longer covered:        {', '.join(lost)}\n"
                  "  (whatever reaches the server by one of these now refuses it; to cover one again, run this with "
                  "--reissue-certs --host NAME)\n")
    if fresh:
        out.write(f"  new node accounts:        {', '.join(fresh)}\n")
    zone_changed = bool(cfg.timezone and cfg.env_path.exists() and set_env_timezone(cfg.env_path, cfg.timezone))
    if cfg.pins and cfg.env_path.exists():
        set_env_values(cfg.env_path, cfg.pins)
    env_state = write_env(cfg, lan, replace=reissue)
    if cfg.timezone and set_env_timezone(cfg.env_path, cfg.timezone):  # of a file that was made meanwhile
        zone_changed = True
    if cfg.pins:
        set_env_values(cfg.env_path, cfg.pins)
    out.write(f"  compose settings file:    {env_state}\n")
    if env_state == "differs":
        # never "delete it": what an upgrade, a restore or a bundle wrote into it is nowhere else
        out.write("  (the file differs from what this run would write; it was kept. To change a setting, edit its line "
                  "and run this again. Do not delete the file: it also says which images this server uses.)\n")
    # From here on this counts, and it is not read again: compose gets these values, also from a person who starts it by
    # hand. A second line behind the lock: somebody can have edited the file meanwhile.
    env = read_env(cfg.env_path)
    if public := not_allowed(cfg, *binds_of(env)):
        now = dataclass_replace(listen, binds=binds_of(env))
        advice = how_to_allow(host, dataclass_replace(cfg, reissue=False), now)
        out.write(f"  {cfg.env_path} now has the address {public}, which is not a private one. The server was not "
                  f"started; do not start it by hand either.\n  {advice}\n")
        return 1
    zone_now = env.get("SW_TIMEZONE")
    out.write(f"  site time zone:           {zone_now or 'UTC'}" + (" (changed)" if zone_changed else "")
              + ("\n" if zone_now else "; set it with --timezone, for example --timezone Europe/Berlin\n"))
    out.write(not_used(cfg.root, env, cfg.env_path))
    if cfg.retention and (not start or not eng):
        out.write("  retention days:           not applied (the stack is not started); run this again once it runs\n")
    if not start or not eng:
        out.write("\nNot started (--no-start). To start it, run this again without --no-start: that "
                  + ("downloads nothing, and" if env.get(PULL_KEY) == "never" else "also")
                  + " makes the first admin account.\n")
        return 0

    image = image_of(env)
    bundled |= env.get(PULL_KEY) == "never"
    trouble, missing = (None, True) if rebuild else image_trouble(host, eng[0], cfg, env, "the stack was not started",
                                                                  bundled)
    if trouble:
        out.write(trouble)
        return 1
    if rebuild and in_use(host, eng[0], cfg.project):  # another init was quicker
        out.write("  This server was started meanwhile, so the image was not built anew and nothing was restarted.\n")
        return 1
    if image == IMAGE and missing:  # never over the name of a release
        out.write("  building the image: this downloads the python base image and its packages from the network, "
                  "and takes a while on a first run...\n")
        version = source_version(host, cfg.root)
        built = compose(host, eng, cfg, "build", env={**env, "SW_BUILD_VERSION": version})
        if not built or built[0] != 0:
            out.write(f"The image build failed. Run it by hand to see why: SW_BUILD_VERSION={version} "
                      f"{' '.join(eng[1])} -f compose.secure.yml --profile {cfg.profile} build\n")
            return 1
        trouble, _ = image_trouble(host, eng[0], cfg, env, "the stack was not started", bundled)
        if trouble:
            out.write(trouble)
            return 1
    else:
        out.write(f"  server image:             {image}; kept. After a source update, run "
                  "scripts/server_upkeep.py upgrade\n")
        if (look := image_check(host, cfg, eng)).status == "warn":
            out.write(f"  ATTENTION, the server may run other code than this folder: {look.detail}.\n  {look.fix}\n")
    # it is there. Compose would look again, and takes an unclear answer for a missing image that it has to build
    done = compose(host, eng, cfg, "up", "-d", "--no-build", env=env)
    if not done or done[0] != 0:
        out.write("The stack did not start. " + (
            "What ran before may be stopped; no data was lost. Run this again with --bundle and the same bundle: that "
            "brings back an image that is gone, and starts the server.\n" if env.get(PULL_KEY) == "never" else
            moved_folder(host, eng[0], cfg, env) or
            "Run the compose command by hand to see why (docs/DEPLOYMENT.md).\n"))
        return 1
    if reissue:
        again = compose(host, eng, cfg, "restart", env=env)
        if not again or again[0] != 0:
            out.write("The new certificates were made, but the stack did not restart, so the old ones may still be in "
                      f"use. Restart it: podman-compose --env-file {shlex.quote(str(cfg.env_path.absolute()))} "
                      f"-p {cfg.project} -f compose.secure.yml --profile {cfg.profile} restart\n")
            return 1
    elif due.exists():  # a broker that ran already would refuse them
        broker = container_id(host, eng[0], "mqtt", cfg.project)  # not by compose, which hides a failure
        again = host.run([eng[0], "restart", broker], timeout=120) if broker else None
        if not again or again[0] != 0:
            out.write("The new accounts were made, but the broker did not restart, so it refuses them. Restart it: "
                      f"podman-compose --env-file {shlex.quote(str(cfg.env_path.absolute()))} "
                      f"-p {cfg.project} -f compose.secure.yml --profile {cfg.profile} restart mqtt\n")
            return 1
    due.unlink(missing_ok=True)
    out.write("  stack:                    started (or already running)\n")
    cid = wait_api(host, eng[0], cfg.project)
    if not cid:
        out.write("The dashboard service did not become healthy in 2 minutes. Look at: podman logs <api container>\n")
        return 1
    if cfg.profile == "full" and not container_id(host, eng[0], "edge", cfg.project):
        out.write("The server runs, but the edge beside it does not. Look at: podman ps -a, and podman logs of the "
                  "edge container. Then run this again.\n")
        return 1

    if cfg.retention:
        state = set_retention(host, eng[0], cid, cfg.retention)
        out.write(f"  retention days:           {state}" + ("; set it on the dashboard instead\n" if state == "failed"
                                                           else "\n"))

    password = None
    admin_ready = False
    count = admin_count(host, eng[0], cid)
    if count is None:
        out.write("  first admin account:      could not be checked; none was made\n")
    elif count > 0 and not reset_admin:
        out.write("  first admin account:      exists; kept\n")
        admin_ready = True
    elif not show_credential:
        out.write("  first admin account:      not made: standard output is not a terminal, and the password is shown "
                  "once, only on a terminal. Run this again in a terminal.\n")
    else:
        password = secrets.token_urlsafe(18)
        if set_admin(host, eng[0], cid, password):
            out.write(f"  first admin account:      {'password reset' if count else 'created'}\n")
            admin_ready = True
        else:
            password = None
            out.write("  first admin account:      could not be made; run this again\n")
    step_done = True
    if reset_step:
        step_done, said = reset_second_step(host, eng[0], cid)
        out.write(f"  second step of {ADMIN}:     {said}\n")
    elif password and count and second_step(host, eng[0], cid):
        out.write(f"  second step of {ADMIN}:     kept: a new password does not remove it. Lost the phone as well? Use "
                  "a recovery code, or run this with --reset-second-step\n")

    # the stack listens on one address, LAN or loopback: a name for the other one would not connect
    broker, bound = binds_of(env)
    api_port = env.get("SW_API_PORT") or "8443"
    names = env.get("SW_HOSTNAME", "").split(",")
    reachable = [n for n in names if n not in ("", "localhost") and (
        n == bound or not is_address(n) or bound == "0.0.0.0" and not n.startswith("127."))]
    scheme_host = reachable[0] if reachable and bound != LOOPBACK else bound
    out.write("\nSignalWeave is running.\n" if admin_ready else
              "\nSignalWeave is running, but there is no admin account to sign in with.\n")
    out.write(f"  Dashboard:       https://{scheme_host}:{api_port}\n")
    if LOOPBACK in (broker, bound):
        what = "it" if broker == bound else "the broker" if broker == LOOPBACK else "the dashboard"
        out.write(f"  Only here:       {what} listens on this computer alone. For other devices and nodes run this "
                  "with --bind ADDRESS --reissue-certs\n")
    ca = Path(os.path.abspath(cfg.root / os.path.expanduser(env.get("SW_SECRETS") or "secrets"))) / "ca.crt"
    out.write(f"  CA certificate:  {ca}  (trust it in your browser; copy it to each edge)\n")
    if password:
        out.write(f"  First admin:     {ADMIN} / {password}\n")
        out.write("  This password is shown once and is not stored anywhere in readable form.\n")
        out.write("  If you lose it: python3 scripts/signalweave_init.py --reset-admin\n")
    if not admin_ready:
        out.write("\nNext: run this again in a terminal (it makes the first admin account), or with --reset-admin "
                  "if one exists.\n")
        return 1
    out.write("\nNext: open the dashboard, sign in and trust the CA certificate. "
              + ("Nodes cannot connect yet, see above" if broker == LOOPBACK else
                 f"Then install the Pi: python3 scripts/pi_deploy.py --host user@pi --node {nodes[0]}"
                 + (f" --bundle {shlex.quote(str(cfg.bundle)) if cfg.bundle else 'DIR'}"
                    if env.get(PULL_KEY) == "never" else "") if nodes else
                 "Then add a Pi: run this again with --node <name>") + " (docs/INSTALL.md).\n")
    return 0 if step_done else 1


def in_use(host: Host, engine: str, project: str) -> bool:
    """Whether the project has containers, also stopped ones, or a volume. True if the engine does not say."""
    boxes = host.run([engine, "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"])
    volumes = host.run([engine, "volume", "ls", "-q"])
    if not boxes or not volumes or boxes[0] != 0 or volumes[0] != 0:
        return True
    return bool(boxes[1].strip()) or any(v.startswith(f"{project}_") for v in volumes[1].split())


class NoAnswer(ValueError):
    """The engine did not say what was asked, which is no "no"."""


def image_version(host: Host, engine: str, image: str, sure: bool = False) -> str | None:
    """The source version that the image was built with; None if it carries none, or, unless `sure`, if the engine
    does not say."""
    got = host.run([engine, "image", "inspect", "--format", "{{json .Config.Env}}", image])
    try:
        env = json.JSONDecoder().raw_decode(got[1].lstrip())[0] if got and got[0] == 0 else ""  # warnings can follow
    except ValueError:
        env = ""
    if sure and not (env is None or isinstance(env, list) and all(isinstance(v, str) for v in env)):
        raise NoAnswer(f"{engine} did not say which version the image {image} is.")
    found = re.search(r'"SW_VERSION=([0-9A-Za-z.-]{1,60})"', json.dumps(env))
    return found[1] if found and found[1] != "unknown" else None


def image_id(host: Host, engine: str, image: str) -> str | None:
    """None only if the engine says that there is no such image. NoAnswer if it gives no clear answer: whoever took
    that for a free name would move somebody's image."""
    got = host.run([engine, "image", "inspect", "--format", "{{.Id}}", image])
    if got and got[0] == 0 and (found := re.match(r"(?:sha256:)?([0-9a-f]{64})\s", got[1] + "\n")):
        return found[1]
    if engine == "podman":
        gone = (host.run([engine, "image", "exists", image]) or (None,))[0] == 1
    else:
        gone = bool(got and "no such image" in got[1].lower())
        if got and got[0] and not gone:  # the words differ between versions, and where docker is podman
            listed = host.run([engine, "image", "ls", "-q", "--filter", f"reference={image}"])
            gone = bool(listed and listed[0] == 0 and not listed[1].strip())
    if not gone:
        raise NoAnswer(f"{engine} did not say whether it has the image {image}.")
    return None


# ---------------------------------------------------------------- command line

def parse(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="preflight only: read and probe, change nothing")
    ap.add_argument("--json", action="store_true", help="with --check: machine-readable result")
    ap.add_argument("--secrets", type=Path, default=ROOT / "secrets", help="secrets directory (default ./secrets)")
    ap.add_argument("--env-file", type=Path, help="compose settings file to write (default ./signalweave.env)")
    ap.add_argument("--host", action="append", default=[], help="DNS name or IP edges will use (repeatable)")
    ap.add_argument("--bind", metavar="ADDRESS",
                    help="this machine's IPv4 address on which broker and dashboard listen (default: the one towards "
                    "the default route, without one a --host that is an address of this machine); 127.0.0.1 for a "
                    "trial on this computer alone. A settings file that exists is kept: add --reissue-certs to move "
                    "the server. Not saved in a setup profile")
    ap.add_argument("--node", action="append", default=[], help="node id: make its account, or check it with --check")
    ap.add_argument("--stack", choices=["server", "full"], help="compose profile (default server)")
    ap.add_argument("--profile", metavar="FILE", help="setup profile to read. The words server and "
                    "full still mean --stack, as before; for a file of that name write ./server")
    ap.add_argument("--save-profile", type=Path, metavar="FILE",
                    help="write the choices of this run to a setup profile (no secret goes in it)")
    ap.add_argument("--retention", action="append", default=[], metavar="CATEGORY=DAYS",
                    help="keep events of a retention category this many days (repeatable; applied to a started stack)")
    ap.add_argument("--timezone", metavar="AREA/CITY",
                    help="the site's time zone, for days, hours and times on the dashboard (default UTC); on an "
                    "existing install it changes only this setting")
    ap.add_argument("--project", default=PROJECT, help="compose project name (default signalweave)")
    ap.add_argument("--api-port", type=int, help="default 8443")
    ap.add_argument("--mqtt-port", type=int, help="default 8883")
    ap.add_argument("--camera", help="video device to check (edge side), for example /dev/video0")
    ap.add_argument("--core-db", type=Path, help="with --check: also compare --node with ids in this core database")
    ap.add_argument("--no-start", action="store_true", help="write secrets and settings, do not start the stack")
    ap.add_argument("--rebuild", action="store_true",
                    help="first install only: build the server image from this folder although there is one")
    ap.add_argument("--bundle", type=Path, metavar="DIR", help="first install without internet: take the images from "
                    "this folder, which offline_bundle.py made (experimental, podman on amd64 only)")
    ap.add_argument("--online", action="store_true",
                    help="a server that was installed from a bundle may download again, from now on")
    ap.add_argument("--reset-admin", action="store_true", help="make a NEW password for the admin account")
    ap.add_argument("--reset-second-step", action="store_true",
                    help="the admin lost the phone and the recovery codes: turn the second step at sign-in off")
    ap.add_argument("--allow-public-bind", action="store_true",
                    help="bind to a LAN address that is not private (open to whoever can reach it)")
    ap.add_argument("--reissue-certs", action="store_true",
                    help="replace the broker and API certificates; they keep the names they have")
    ap.add_argument("--drop-host", action="append", default=[], metavar="NAME",
                    help="with --reissue-certs: leave this name or address out of the new certificates (repeatable)")
    a = ap.parse_args(argv)
    if a.profile in ("server", "full"):  # the old spelling of --stack
        a.stack = a.stack or a.profile
        a.profile = None
    for p in (a.api_port, a.mqtt_port):
        if p is not None and not 1 <= p <= 65535:
            ap.error("port out of range")
    if a.check and a.save_profile:
        ap.error("--check changes nothing, so it cannot write a profile")
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,40}", a.project):
        ap.error("project name: lowercase letters, digits, - and _")
    if a.rebuild and (a.check or a.no_start):
        ap.error("--rebuild goes with neither --check nor --no-start")
    if a.bundle and (a.rebuild or a.online):
        ap.error("--bundle goes with neither --rebuild nor --online")
    if a.online and (a.check or a.no_start or a.rebuild):
        ap.error("--online goes with none of --check, --no-start and --rebuild")
    if a.reset_second_step and (a.check or a.no_start):
        ap.error("--reset-second-step goes with neither --check nor --no-start")
    if a.drop_host and not a.reissue_certs:
        ap.error("--drop-host goes with --reissue-certs")
    if {n.lower() for n in a.drop_host} & {n.lower() for n in a.host}:
        ap.error("--host and --drop-host name the same")
    if a.json and not a.check:
        ap.error("--json goes with --check")
    return a


def choices(a: argparse.Namespace):
    """The setup profile (if any) with the command line on top: what is typed wins, lists are joined."""
    given = sp.Profile(api_port=a.api_port, mqtt_port=a.mqtt_port, stack=a.stack, hosts=list(dict.fromkeys(a.host)),
                       nodes=list(dict.fromkeys(a.node)), timezone=a.timezone)
    for item in a.retention:
        key, _, days = item.partition("=")
        try:
            given.retention[key] = int(days)
        except ValueError:
            raise sp.ProfileError("bad_value") from None
    # Typed hosts and node ids are not checked here: the preflight reports them as rows (so --check --json stays
    # structured) and a saved profile is validated when written. Typed retention has no preflight row, so check it now.
    sp.validate(sp.Profile(retention=given.retention))
    base = sp.load(Path(a.profile)) if a.profile else sp.Profile()
    return sp.merge(base, given)


class UnknownZone(ValueError):
    def __str__(self) -> str:
        return ("Unknown time zone. Use a name of the time zone database, such as Europe/Berlin or America/New_York "
                "(timedatectl list-timezones lists them). Nothing was changed.")


def configure(a: argparse.Namespace) -> tuple[sp.Profile, Config]:
    """What the command line, the setup profile and, for a reissue, the settings file ask for. ProfileError or
    UnknownZone if it cannot be used."""
    chosen = choices(a)
    if chosen.timezone is not None and not timezone_known(chosen.timezone):
        raise UnknownZone
    kept = kept_ports(a.env_file or ROOT / "signalweave.env") if a.reissue_certs else {}
    dropped = {n.lower() for n in a.drop_host}  # also of a setup profile
    hosts = [h for h in chosen.hosts if h.lower() not in dropped]
    return chosen, Config(secrets_dir=a.secrets, env_file=a.env_file, hosts=hosts, nodes=chosen.nodes,
                          drop_hosts=a.drop_host,
                          api_port=chosen.api_port or kept.get("SW_API_PORT", 8443),
                          mqtt_port=chosen.mqtt_port or kept.get("SW_MQTT_PORT", 8883),
                          profile=chosen.stack or "server", project=a.project, camera=a.camera, core_db=a.core_db,
                          check_only=a.check, allow_public_bind=a.allow_public_bind, retention=chosen.retention,
                          timezone=chosen.timezone, bind=a.bind, reissue=a.reissue_certs, bundle=a.bundle)


def main(argv: list[str] | None = None, host: Host | None = None, out=None) -> int:
    a = parse(argv)
    host = host or Host()
    out = out or sys.stdout

    def refuse(why: str) -> int:
        out.write((to_json([], why) if a.json else why) + "\n")
        return 1
    if a.check:
        return work(a, host, out, refuse)
    secrets_at = Path(os.path.realpath(a.secrets))
    if secrets_at.parent == secrets_at or secrets_at == Path(os.path.realpath(a.env_file or ROOT / "signalweave.env")):
        return refuse("The secrets need a directory of their own: not the top of the file system, and not the settings "
                      "file. Give another path with --secrets. Nothing was changed.")
    if not fits(a.secrets.absolute()):
        return refuse(NO_PLACE + (f" {RENAME}" if a.secrets.is_dir() else ""))
    try:  # before anything is read: what is decided from it has to hold until the end
        with alone(a.env_file or ROOT / "signalweave.env"), alone(a.secrets):
            return work(a, host, out, refuse)
    except Busy:
        return refuse(init_secrets.BUSY)
    except NoLock as exc:
        return refuse(f"The settings file or the secrets directory cannot be used: {exc}. Nothing was changed.")


def work(a: argparse.Namespace, host: Host, out, refuse) -> int:
    env_file = a.env_file or ROOT / "signalweave.env"
    if os.path.lexists(env_file) and not env_file.is_file():  # reading a pipe would wait for ever
        return refuse(f"{'The settings file' if a.json else env_file} is there, but it is not a file, or it is a link "
                      "to one that is gone. Remove it, or give another path with --env-file. Nothing was changed.")
    try:
        read_env(env_file)
    except Unclear as exc:
        return refuse(f"{exc} Nothing was changed.")
    except UnicodeDecodeError:
        return refuse(f"{'The settings file' if a.json else env_file} {NOT_TEXT} Nothing was changed.")
    except (OSError, ValueError):  # none, or not readable: said below
        pass
    try:
        chosen, cfg = configure(a)
        results = preflight(host, cfg) if a.check else []
    except (sp.ProfileError, UnknownZone) as exc:
        return refuse(str(exc))
    except Exception:  # noqa: BLE001 - whatever it is, no check was made, and its text can hold a path
        return refuse("The check could not be made, or a file that was given could not be read. Look at the paths "
                      "given with --env-file, --secrets, --profile and --core-db. Nothing was changed.")
    if a.check:
        if a.json:
            out.write(to_json(results) + "\n")
        else:
            failed = any(r.status == "fail" for r in results)
            render(results, out, "run this again without --check to set the server up." if a.bundle and not failed else
                   next_step_for(results, True))
        return 1 if any(r.status == "fail" for r in results) else 0
    if a.bundle and a.save_profile:  # before anything is written
        rows = preflight(host, cfg, want={"git", "bundle"})
        if any(r.status == "fail" for r in rows):
            render(rows, out, next_step_for(rows, False))
            return 1
    if a.save_profile:
        # the node ids and sensors of a profile read here pass through, so one file can serve server and edge
        keep = sp.Profile(api_port=cfg.api_port, mqtt_port=cfg.mqtt_port, stack=cfg.profile, hosts=chosen.hosts,
                          nodes=chosen.nodes, retention=chosen.retention, node_id=chosen.node_id,
                          sensors=chosen.sensors, timezone=chosen.timezone)
        try:
            state = sp.write(a.save_profile, keep)
        except (sp.ProfileError, OSError) as exc:
            out.write(f"Setup profile not written: {exc}\n")
            return 1
        out.write(f"Setup profile {a.save_profile}: {state}. It holds choices only, no secret.\n")
    try:
        return init(host, cfg, out, start=not a.no_start, reset_admin=a.reset_admin, reissue=a.reissue_certs,
                    rebuild=a.rebuild, reset_step=a.reset_second_step, online=a.online)
    except Unclear as exc:  # somebody edited it meanwhile
        return refuse(f"{exc} The server was not started; do not start it by hand either before that is done.")


if __name__ == "__main__":
    sys.exit(main())
