#!/usr/bin/env python3
"""Back up, restore, upgrade and roll back a server that scripts/signalweave_init.py set up (docs/DEPLOYMENT.md).

    python3 scripts/server_upkeep.py backup                     # one new directory below ./backups
    python3 scripts/server_upkeep.py restore backups/<name>     # into a project, secrets directory and settings
                                                               # file that do not exist yet
    python3 scripts/server_upkeep.py upgrade                    # backup, build this source tree, switch, check;
                                                               # goes back by itself if the new version is not healthy
    python3 scripts/server_upkeep.py rollback backups/<name>    # the version that ran when an upgrade made this backup
    python3 scripts/server_upkeep.py prepare                    # (or with --bundle DIR) build this source tree: the
                                                               # dashboard can switch to it (server_helper.py install)

Without internet, `upgrade --bundle DIR`, `prepare --bundle DIR` and `restore --bundle DIR` take the images from a
folder that offline_bundle.py made (experimental, docs/INSTALL.md). The source tree has to be in the version of that
bundle before.

Add --dry-run to any of them: it prints the steps and changes nothing.

A backup is a private directory (0700, files 0600) with a verified copy of the events and of the accounts, all secrets
(the CA key too) and the settings file. Whoever has it can read the events and pose as the server or any node: keep it
encrypted, on another disk, and dispose of it under the site's retention rules. Deletions do not reach it. It leaves out
sign-in sessions, the broker's queue and the data of an edge in the same stack.

Core and the dashboard are stopped while their files are copied; the broker is not. Nodes keep what core has not
confirmed and send it afterwards. The copying is done by the snapshot tool of the image that runs, in a container
without network. No image is pulled or published by name, and no image or volume is removed, except the volume
that a `restore` which failed had just made.

Verified only with rootless podman on amd64. SQLite only: a server on PostgreSQL is refused.
Exit status: 0 done; 1 refused, failed or interrupted, and the server is as it was (after a failed upgrade: back on the
old version); 3 the server needs a person, the last lines say what for.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets as random_names
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import init_secrets  # noqa: E402  (same directory)
import signalweave_init as si  # noqa: E402

ROOT = si.ROOT
MANIFEST, SETTINGS, CORE, ACCOUNTS, SECRETS = "backup.json", "settings.env", "core.db", "auth.db", "secrets"
FORMAT = 1
DB_PATH = "/data/core.db"      # compose.secure.yml
OWN_TOOL, HOST_TOOL = "/app/scripts/core_snapshot.py", "/run/sw/core_snapshot.py"
USING = ("core", "api")        # the services that have the database open
COPY_S = 3600                  # the longest one copy or check may take
WORK = "/data/.sw-upkeep"      # where a restored database is made ready, on the volume
NO_ANSWER = "no answer in time"
UNFINISHED = ".unfinished-restore"  # in the secrets directory of a restore until its data and settings are there
RESTORED = "signalweave.restore"    # label of a volume that a restore made
LOCAL_BROKER = "localhost/signalweave-broker:"  # and the begin of its id: what a broker from a bundle is called here
BROKER_NAME = re.compile(re.escape(LOCAL_BROKER) + "([0-9a-f]{12})")
FROM_COMMIT = re.compile(r"([0-9A-Za-z.]{1,20}-([0-9a-f]{12,40}))(?:-\w+)?")  # a version; the end: of a changed tree
NOT_RUN = 125                  # podman's exit status when the container did not start
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
# For a server with a helper (server_helper.py, ADR-0043), in `state_dir`: that there is one, and how far a command got
HELPER, JOURNAL, PREPARED, RUNNING = "helper.json", "upkeep.json", "prepared.json", "running.json"
STAMP = "%Y-%m-%dT%H:%M:%SZ"
LOG, LOG_BYTES = "helper.log", 1_000_000  # of the helper. Then it begins anew, and the one before is kept
LOST, LOST_TOLD = "lost.txt", "lost-told.txt"  # beside the data that a way back replaced: what it does not have
WRITTEN = (si.IMAGE_KEY, si.BROKER_KEY, si.PULL_KEY)  # the settings that these commands themselves write
# What an upgrade or a way back takes from this folder beside the image. The helper refuses if it is not as it was
GOES_ALONG = ("compose.secure.yml", "infrastructure/docker/mosquitto.secure.conf", "infrastructure/docker/edge.toml",
              "scripts/server_helper.py", "scripts/server_upkeep.py", "scripts/signalweave_init.py",
              "scripts/init_secrets.py", "scripts/core_snapshot.py", "apps/edge/signalweave_edge/setup_profile.py")
IMAGE_RE = re.compile(r"[a-z0-9][A-Za-z0-9._/:-]{0,200}")  # `source_version` can end in a time, with a T

# Run inside a container of the image. Fixed text; arguments follow as argv.
PROBE = """import json, os
try:
    from signalweave_core.storage import SCHEMA_VERSION as schema
except ImportError:
    schema = 1
size = lambda p: os.path.getsize(p) if os.path.exists(p) else 0
print(json.dumps({"tool": os.path.exists("/app/scripts/core_snapshot.py"), "schema": schema,
                  "core": size("/data/core.db"), "all": sum(size("/data/" + n) for n in
                  ("core.db", "core.db-wal", "auth.db", "auth.db-wal"))}))"""
# a copy of a server must not send alerts as if it were the server: an admin switches that on again (ADR-0028)
PAUSE_ALERTS = """import json, sqlite3
db = sqlite3.connect("/data/core.db")
paused = False
with db:
    for key in ("alert_delivery", "alert_mail"):
        row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        held = json.loads(row[0]) if row else {}
        if held.get("enabled"):
            held.update(enabled=False, paused=True)
            db.execute("UPDATE settings SET value=? WHERE key=?", (json.dumps(held, sort_keys=True), key))
            paused = True
        db.execute("DELETE FROM settings WHERE key=?", (key + "_test",))
if paused:
    print("paused")
db.close()"""
RAW_COPY = """import os, shutil, sys
name, to = sys.argv[1:]
for end in ("", "-wal", "-shm", "-journal"):
    if os.path.exists(f"/data/{name}{end}"):
        fd = os.open(f"{to}/{name}{end}", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with open(f"/data/{name}{end}", "rb") as src, os.fdopen(fd, "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
            dst.flush(); os.fsync(dst.fileno())"""
MAKE_WORK = """import os, shutil, sys
shutil.rmtree(sys.argv[1], ignore_errors=True)
os.mkdir(sys.argv[1], 0o700)"""
FILES = """import os
for n in sorted(os.listdir("/data")):
    if n.startswith(("core.db", "auth.db")):
        s = os.stat(f"/data/{n}")
        print(n, s.st_ino, s.st_size, s.st_mtime_ns)"""
# How many accounts have a second step, if the code of this image does not know what that is
STEPS_LOST = """import importlib.util, sqlite3
db = sqlite3.connect("file:/data/auth.db?mode=ro", uri=True)
there = db.execute("SELECT 1 FROM sqlite_master WHERE name='second_step'").fetchone()
known = importlib.util.find_spec("signalweave_api.secondstep")
print(0 if known or not there else db.execute("SELECT count(*) FROM second_step").fetchone()[0])"""
# How many accounts see only some places (ADR-0041), if the code of this image does not know that
LIMITS_LOST = """import importlib.util, sqlite3
db = sqlite3.connect("file:/data/auth.db?mode=ro", uri=True)
there = db.execute("SELECT 1 FROM sqlite_master WHERE name='limited'").fetchone()
known = importlib.util.find_spec("signalweave_api.places")
print(0 if known or not there else db.execute("SELECT count(*) FROM limited").fetchone()[0])"""
# How many accounts wait for a password of their own (ADR-0042), if this image does not know that. `only-admin` marks
# those that it shuts out in the same way as a given password, and nothing tells them apart. One that sees only some
# places is left out where this image does not know limits: it cannot sign in there
GIVEN_LOST = """import importlib.util, sqlite3
db = sqlite3.connect("file:/data/auth.db?mode=ro", uri=True)
there = db.execute("SELECT 1 FROM sqlite_master WHERE name='given_passwords'").fetchone()
known = importlib.util.find_spec("signalweave_api.accounts")
count = "SELECT count(*) FROM users u JOIN given_passwords g ON g.name=u.name AND g.salt=u.salt"
limited = db.execute("SELECT 1 FROM sqlite_master WHERE name='limited'").fetchone()
if limited and not importlib.util.find_spec("signalweave_api.places"):
    count += " WHERE u.name NOT IN (SELECT name FROM limited)"
print(0 if known or not there else db.execute(count).fetchone()[0])"""
# All of it or nothing: what was moved is moved back. The live file has a second name until its successor is there.
PUT_IN_PLACE = """import os, pwd, shutil, sys
work, *names = sys.argv[1:]
back = []
try:
    who = pwd.getpwnam("signalweave")
    for name in names: os.chown(f"{work}/{name}", who.pw_uid, who.pw_gid)
    os.chown("/data", who.pw_uid, who.pw_gid)
    for name in names:
        live, was = f"/data/{name}", f"{work}/was-{name}"
        for end in ("-wal", "-shm", "-journal"):
            if os.path.exists(live + end):
                os.replace(live + end, was + end)
                back.append((was + end, live + end))
        if os.path.exists(live): os.link(live, was)
        os.replace(f"{work}/{name}", live)
        back.append((was, live) if os.path.exists(was) else (live, f"{work}/{name}"))
    fd = os.open("/data", os.O_RDONLY); os.fsync(fd)
except BaseException:
    for new, old in reversed(back): os.replace(new, old)
    raise
shutil.rmtree(work, ignore_errors=True)"""
CLEAR = "import shutil, sys; shutil.rmtree(sys.argv[1], ignore_errors=True)"
# Asks the running API over TLS, with the metrics token read inside its container: no secret in an argument.
ASK_VERSION = """import re, ssl, urllib.request as u
token = open("/run/sw/metrics-token").read().strip()
q = u.Request("https://127.0.0.1:8080/metrics", headers={"Authorization": "Bearer " + token})
text = u.urlopen(q, context=ssl.create_default_context(cafile="/run/sw/ca.crt"), timeout=60).read().decode()
m = re.search(r'^signalweave_build_info{version="([^"]*)"} 1$', text, re.M)
print("version", m.group(1) if m else "-")"""

POSTGRES = ("This server keeps its events in PostgreSQL (experimental). This command handles only SQLite servers, and "
            "nothing was changed. Use PostgreSQL's own backup tools for the events.")


BUNDLED = "This server was installed from a bundle, so nothing is downloaded for it without being asked."


class Stop(Exception):
    """An expected end; the message is for the person."""


class Missing(Stop):
    """podman does not list a container that has to exist. `rows`: those that it lists."""

    def __init__(self, services: set[str], rows: list[dict]):
        super().__init__(f"podman lists no container of {' and '.join(sorted(services))}, which this server has.")
        self.services, self.rows = services, rows


class NeedsPerson(Exception):
    """The server is not running as it should and this script cannot mend it."""


class Interrupted(BaseException):
    """Ctrl-C, SIGTERM or SIGHUP (a lost SSH session)."""


class Signals:
    """A signal is only noted when it comes. Nothing is raised from a handler, so none can strike between two steps:
    `check` acts on it, before and after each command that is run. That happens once; what follows is the way back,
    which a second signal must not stop."""

    def __init__(self):
        self.came = self.over = False
        self.holding = 0

    def note(self, *_) -> None:
        if self.holding and not self.came and not self.over:
            try:
                os.write(2, b"\nInterrupted: this step is finished first.\n")
            except OSError:
                pass
        self.came = True

    def pending(self) -> bool:
        return self.came and not self.holding and not self.over

    def check(self) -> None:
        if self.pending():
            self.over = True
            raise Interrupted

    @contextmanager
    def held(self):
        """What must not stop halfway. A signal that comes meanwhile counts at the next `check` after it."""
        self.holding += 1
        try:
            yield
        finally:
            self.holding -= 1

    def whole(self, do):
        """Run `do` to its end, and only then act on a signal. A killed `podman start` or `stop` leaves containers in
        a state that the next command can fail on."""
        with self.held():
            result = do()
        self.check()
        return result


class Host(si.Host):
    interrupted = staticmethod(lambda: False)  # asked while a command runs; true ends it early

    def run(self, cmd, timeout=15, input=None, env=None, cwd=None):
        """As in signalweave_init, but the command gets its own session. Ctrl-C then reaches only this script, and a
        timeout ends the helpers of podman-compose too, which would otherwise wait on for ever. None also if a signal
        ended it."""
        if self.which(cmd[0]) is None:
            return None
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, errors="replace", cwd=cwd,
                                 env=si.command_env(env), start_new_session=True)
        except OSError:
            return None
        end = time.monotonic() + timeout
        try:
            while True:
                try:
                    out, _ = p.communicate(input, timeout=max(0.0, min(0.3, end - time.monotonic())))
                    return p.returncode, out or ""
                except subprocess.TimeoutExpired:
                    input = None  # it was given with the first call
                    if time.monotonic() >= end or self.interrupted():
                        return None
        finally:
            if p.returncode is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.communicate()

    def monotonic(self) -> float:
        return time.monotonic()

    def home(self) -> Path:
        return Path.home()

    def boot(self) -> str:
        """The number of this start of the machine."""
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def write_new(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Never over an existing file. One that could not be written to its end is removed again, here and not by the
    caller: only this function knows that the file is its own."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        path.chmod(mode)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def make_dirs(root: Path, below: Path, mode: int) -> None:
    """Every directory from `root` down to `root/below`, each with this mode."""
    for d in (*reversed(below.parents[:-1]), *([below] if below.parts else [])):
        (root / d).mkdir(exist_ok=True)
        (root / d).chmod(mode)


def quoted(*things) -> str:
    """For a command that a person pastes into a shell."""
    return shlex.join(map(str, things))


def compose_path(text: str, tree: Path) -> str:
    """The file or directory that compose makes of a setting in this source tree (podman-compose 1.5.0: `~`, then below
    the directory of the compose file; no link is followed)."""
    return os.path.abspath(os.path.join(tree, os.path.expanduser(text.strip("'\""))))


def paths_in(env: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if "/" in v and k not in (
        "SW_SECRETS", "SW_IMAGE", "SW_BROKER_IMAGE", "SW_TIMEZONE") and "://" not in v and v.strip("'\"") != os.devnull}


def paths_in_secrets(env: dict[str, str], tree: Path) -> dict[str, str]:
    """The settings that name something in the secrets directory, with its path below that."""
    top = compose_path(env.get("SW_SECRETS", "secrets"), tree)
    return {k: os.path.relpath(path, top) for k, v in paths_in(env).items()
            if Path(path := compose_path(v, tree)).is_relative_to(top)}


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def state_dir(host: Host, project: str) -> Path:
    """What the helper of a server knows. In the home directory of the account, where no container comes."""
    return host.home() / ".local/state/signalweave" / project


def keep(path: Path, what: dict) -> None:
    """In one step, and on the disk when this returns."""
    init_secrets.replace(path, (json.dumps(what, indent=1, sort_keys=True) + "\n").encode(), 0o600)
    sync_dir(path.parent)


def kept(path: Path) -> dict:
    """{} if it is not there or cannot be read."""
    try:
        got = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def journal(notes: Path) -> dict:
    """How far the last command on this server got. `stage`: "stopped" (nothing else was done yet, so start what `ran`),
    "switching" (go back to `backup`), "ended", or "person" (somebody has to look). One that is there and says nothing
    is for a person."""
    got = kept(notes / JOURNAL)
    if got.get("stage") in ("stopped", "switching", "ended", "person"):
        return got
    return {"stage": "person"} if os.path.lexists(notes / JOURNAL) else {}


def unfinished(note: dict) -> bool:
    return note.get("stage", "ended") != "ended"


def along(root: Path, env: dict[str, str], but: tuple[str, ...] = (si.IMAGE_KEY,)) -> dict[str, str]:
    """name -> checksum of what this folder adds to an image, and of the settings without those in `but`."""
    said = json.dumps({k: v for k, v in env.items() if k not in but}, sort_keys=True)
    return {"settings": hashlib.sha256(said.encode()).hexdigest()} | {
        n: sha256(root / n) if (root / n).is_file() else "" for n in GOES_ALONG}


def log_to(path: Path, now, text: str) -> None:
    """Lines with the time, and on the disk when this returns: what a snapshot does not have is told only once."""
    new = not path.exists()
    if not new and path.stat().st_size > LOG_BYTES:
        os.replace(path, f"{path}.1")
        new = True
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
        f.writelines(f"{now:%Y-%m-%dT%H:%M:%SZ} {line}\n" for line in text.splitlines() if line.strip())
        f.flush()
        os.fsync(f.fileno())
    if new:
        sync_dir(path.parent)


class Upkeep:
    """One command on one server. Four rules, each kept in one place (ADR-0043), because two reviews found the same kind
    of fault in several:

    1. Nothing ends as done, and no journal is ended, before the services that ran before were all seen running and
       healthy in one list of podman's that is not empty, with the version that the result names (`unseen`). Otherwise
       a person is needed, and hears why. An end is on the disk before anybody is told (`commit`).
    2. Only `listing` asks podman which containers there are. It knows which have to exist: one that is missing is "not
       known". That is asked again, and is then an error (`Missing`).
    3. Without a person, a snapshot takes the place of the data only for the upgrade that made it, and only if nothing
       was stored since (`unused_since`, asked by `Mending.prepare` in server_helper.py). No clock decides that: a
       machine can be off for long, and start with a wrong time. Everything that needs no snapshot is done all the
       same: the new version runs again if it is healthy, else the older one if it accepts the data, else what is
       there if it is one version. A server that is down is the last resort.
    4. What a snapshot does not have is written down before it takes the place of the data (`note_lost`), and is told
       when the way back ends, whoever ends it (`tell_lost`). It counts as told when it is in the helper's log, on the
       disk; without a helper, when the terminal took it. Until then `status` names the file.

    An exception to 1: `server_helper.py install` is a person's word that the server is in order. It wants core and the
    dashboard healthy, and names what else ran before."""
    by = ""        # for whom: "" is a person at a terminal, else the helper's word for it
    task = ""      # what an admin asked for in the dashboard, if this is that
    held = False   # whether the caller holds the lock of the settings file

    def __init__(self, host: Host, out, *, project: str, env_file: Path, root: Path = ROOT, wait_s: float = 180,
                 dry: bool = False):
        self.host, self.out, self.project, self.env_file, self.root = host, out, project, env_file.absolute(), root
        self.wait_s, self.dry = wait_s, dry
        self.volume = f"{project}_core-data"
        self.probes: dict[str, dict] = {}
        self.stamp = f"{host.now():%Y%m%dT%H%M%SZ}"
        self.mark = uuid.uuid4().hex  # of this run: another one can start in the same second
        self.boxes = 0
        self.journal_kept = False
        self.signals = Signals()
        host.interrupted = self.signals.pending
        self.before: tuple[list[tuple], bytes] | None = None  # `state` before anything was done
        self.well: tuple[str, ...] = ()       # of USING, what was healthy before
        self.recorded: str | None = None      # the profile in the backup that a rollback goes back to
        self.kind: str | None = None          # what `profile` found
        self.env: dict[str, str] = {}         # the settings, as they were at the start
        self.edited = ""                      # what was said of a change to them since
        self.image_line = ""                  # SW_IMAGE as this command found or wrote it
        self.along: dict[str, dict[str, str | None]] = {}  # server image: the settings that change together with it
        self.changed: dict[str, str | None] = {}           # those that the settings file has now
        self.brokers: dict[str, str] = {}     # server image: the broker's image that it is started with
        self.broker_before = ""               # the id of the broker's image that ran, if it is known
        self.wrote: dict[Path, tuple] = {}    # settings and secret files: (what was there, what this command made)
        self.named = ""                       # the image in the settings file before
        self.secrets = Path()                 # the directory that the settings file names
        self.touched = False                  # whether anything was stopped or switched
        self.unwell: str | None = None        # said at the end, with exit status 3, whatever else went wrong
        self.kept_image = False               # whether an image was built, loaded or named
        self.from_bundle = False              # whether it was installed from one, also if it may download now
        self.bundled = ""                     # what to do instead, if this server may not download
        self.logs_kept = False                # those of core and of the dashboard, before going back
        self.notes = state_dir(host, project)       # where a helper looks, if this server has one
        self.left: dict = {}                  # the journal of the command before
        self.known: set[str] = set()          # the services whose containers have to exist now
        self.action = ""                      # which command this is
        self.noted: dict = {}                 # what this command wrote there
        self.unsaved: dict = {}               # what it had to write there at the end and could not
        self.finished = False                 # it is done: the version that it names runs, and that was looked at
        self.ours: set[str] | None = None     # what ran before, if this server has a helper that knows it
        self.unsaid = 0                       # how often a line could not be written
        self.lost: list[Path] = []            # lists of what a snapshot did not have, that were told now

    # -- talking ---------------------------------------------------------------------------------------
    def say(self, text: str) -> None:
        try:  # a terminal that is gone must not stop the way back
            self.out.write(text + "\n")
            self.out.flush()
        except (OSError, ValueError):
            self.unsaid += 1

    def change(self, text: str, do, planned=None):
        """The only way anything is changed: say it, then do it. A dry run says it and goes on with `planned`."""
        self.say(("  would: " if self.dry else "  ") + text)
        return planned if self.dry else do()

    # -- asking podman ---------------------------------------------------------------------------------
    def run(self, cmd: list[str], **kw) -> tuple[int, str] | None:
        self.signals.check()
        got = self.host.run(cmd, **kw)
        self.signals.check()
        return got

    def ask(self, *cmd: str, timeout: float = 60) -> str | None:
        got = self.run(["podman", *cmd], timeout=timeout)
        return got[1].strip() if got and got[0] == 0 else None

    def containers(self, *services: str) -> list[dict]:
        """Without those of `podman-compose run`, which are not the service."""
        found = self.listing(f"label=com.docker.compose.project={self.project}", self.known)
        return [c for c in found if not c["once"] and (not services or c["service"] in services)]

    def listing(self, which: str, known: set[str]) -> list[dict]:
        """Rule 2. The only place that asks podman which containers there are, those that do not run too. `known`: the
        services that have to be among them. podman can give an empty list, or a part of it, and call that fine. After
        compose it is not known what there has to be, so core and the dashboard are also asked for by name: the
        database is touched only when they do not run."""
        rows, missing = None, set()
        for again in (True, True, False):
            rows = self.rows(self.ask("ps", "-a", "--filter", which, "--format", "json"))
            there = {c["service"] for c in rows or []}
            missing = known - there
            if rows is not None and not missing:
                missing = {s for s in USING if s not in there and self.exists(s)}
            if rows is not None and not missing:
                return rows
            if again:
                self.host.sleep(2)
        if rows is None:
            raise Stop("podman did not say which containers there are (podman ps -a).")
        raise Missing(missing, rows)

    def exists(self, service: str) -> bool:
        """Also if podman does not say."""
        got = self.run(["podman", "container", "exists", f"{self.project}_{service}_1"], timeout=60)
        return not got or got[0] != 1

    def rows(self, text: str | None) -> list[dict] | None:
        """None if that is no answer. A warning can stand before it: the two outputs of a command come as one.
        `podman-compose run core` makes a container with the labels of core, number and all (seen with 1.6.0), and only
        its name is another one: signalweave_core_tmp15206 instead of signalweave_core_1. `once`: such a one."""
        if text is None:
            return None
        try:
            got = json.loads(text[max(text.find("\n[") + 1, 0):] or "null") or []
            rows = [{"id": r["Id"], "service": (r.get("Labels") or {}).get("com.docker.compose.service"),
                     "running": r.get("State") == "running", "image_id": r.get("ImageID", ""),
                     "image": r.get("Image", ""), "names": r.get("Names") or []} for r in got]
            for c in rows:
                c["once"] = bool(c["service"] and c["names"]) and not any(re.fullmatch(
                    rf"{re.escape(self.project)}[_-]{re.escape(c['service'])}[_-]\d+", n) for n in c["names"])
                if c["once"]:
                    c["service"] = None
            return rows
        except (ValueError, KeyError, TypeError, AttributeError):
            return None

    def image_id(self, name: str) -> str | None:
        return self.ask("image", "inspect", "--format", "{{.Id}}", name)

    def known_id(self, name: str) -> str | None:
        """For where "not there" leads to a build or to a new name: podman has to say so."""
        try:
            return si.image_id(self.host, "podman", name)
        except ValueError as exc:
            self.signals.check()
            raise Stop(f"{exc} Nothing was changed.") from None

    def image_version(self, name: str) -> str | None:
        text = self.ask("image", "inspect", "--format", "{{json .Config.Env}}", name)
        found = [e.partition("=")[2] for e in json.loads(text or "null") or [] if e.startswith("SW_VERSION=")]
        return found[0] if found else None

    def health(self, cid: str) -> str:
        """healthy | starting | unhealthy | stopped ..."""
        text = self.ask("inspect", "--format", "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}",
                        cid)
        state, _, health = (text or "gone").partition(" ")
        return health if state == "running" and health else ("healthy" if state == "running" else state)

    def wait_healthy(self, services: tuple[str, ...], seconds: float) -> bool:
        end = self.host.monotonic() + seconds
        while True:
            try:
                found = {c["service"]: c["id"] for c in self.containers(*services)}
            except Stop:  # no answer is not healthy yet, and no reason to give up what was done so far
                found = {}
            if set(found) == set(services) and all(self.health(i) == "healthy" for i in found.values()):
                return True
            if self.host.monotonic() >= end:
                return False
            self.host.sleep(2)

    def unseen(self, services: set[str], ident: str | None = None, sick: set[str] = frozenset(),
               seconds: float = 0) -> str:
        """Rule 1: why these services cannot be taken for running and healthy, "" if they were all seen so in one list.
        `ident`: the image that core, the dashboard and an edge beside them have to run. `sick`: what was not healthy
        before either, so it only has to run."""
        end = self.host.monotonic() + seconds
        while why := self.unseen_now(services, ident, sick):
            if self.host.monotonic() >= end:
                return why
            self.host.sleep(2)
        return ""

    def unseen_now(self, services: set[str], ident: str | None, sick: set[str]) -> str:
        try:
            found = {c["service"]: c for c in self.containers()}
        except Stop as exc:
            return str(exc).rstrip(".")
        if services and not found:
            return "podman lists no container of this server"
        if idle := sorted(s for s in services if not found.get(s, {}).get("running")):
            return f"{' and '.join(idle)} ran before or belongs to it, and does not run now"
        if ident and any(found[s]["image_id"] != ident for s in {*USING, "edge"} & set(found)):
            return "the containers do not all run that version"
        if ill := sorted(s for s in services - sick if self.health(found[s]["id"]) != "healthy"):
            return f"{' and '.join(ill)} is not healthy"
        return ""

    def running_version(self) -> str | None:
        """What the running API says it is; '-' if it is older than that question, None if it does not answer."""
        for c in self.containers("api"):
            text = self.ask("exec", c["id"], "python", "-c", ASK_VERSION, timeout=90)
            m = re.search(r"^version (\S+)$", text or "", re.M)
            return m.group(1) if m else None
        return None

    # -- one container without a network, on the data --------------------------------------------------
    def box(self, image: str, *argv: str, mounts: list[tuple[Path | str, str, str]], timeout: float = COPY_S) -> \
            tuple[int, str]:
        """Runs as root in the container, which in rootless podman is the user who runs this: what it writes to a
        backup belongs to that user. DAC_OVERRIDE to read the files of core's account, CHOWN to give them back."""
        for again in (True, True, False):
            code, text = self.one_box(image, argv, mounts, timeout)
            if code != NOT_RUN or not again:
                break
            self.host.sleep(2)  # the command never ran, so running it again is safe
        return code, text

    def one_box(self, image: str, argv: tuple[str, ...], mounts: list, timeout: float) -> tuple[int, str]:
        self.boxes += 1
        name = f"{self.project}-upkeep-{self.stamp.lower()}-{self.mark[:8]}-{self.boxes}"
        cmd = ["podman", "run", "--rm", "--pull", "never", "--name", name, "--network", "none", "--read-only",
               "--tmpfs", "/tmp", "--user", "0:0", "--cap-drop", "ALL", "--cap-add", "DAC_OVERRIDE", "--cap-add",
               "CHOWN", "--security-opt", "no-new-privileges", "--workdir", "/tmp"]
        for source, target, mode in mounts:
            cmd += ["-v", f"{source}:{target}:{mode}"]
        self.signals.check()
        got = None
        try:
            got = self.host.run([*cmd, image, *argv], timeout=timeout)
        finally:
            if got is None:  # it may run on, on the data. -v: only what the image made for itself, never a named volume
                with self.signals.held():
                    self.host.run(["podman", "rm", "-f", "-v", name], timeout=60)
        self.signals.check()
        return got or (1, NO_ANSWER)

    def probe(self, image: str, data: bool = True) -> dict:
        """What the image and the volume have. Without `data` the volume is left out: podman would make one."""
        if image not in self.probes:
            code, text = self.box(image, "python", "-c", PROBE, timeout=120,
                                  mounts=[(self.volume, "/data", "ro")] if data else [])
            try:
                self.probes[image] = json.loads(text.strip().splitlines()[-1]) if code == 0 else {}
            except (ValueError, IndexError):
                self.probes[image] = {}
            if not self.probes[image]:
                raise Stop(f"The image {image} could not be run. Nothing was changed.")
        return self.probes[image]

    def tool(self, image: str, *args: str, mounts: list, has_tool: bool | None = None) -> tuple[int, str]:
        """The snapshot tool that belongs to the image, because it knows what that version's database looks like. An
        image from before it was included gets this source tree's."""
        own = self.probe(image)["tool"] if has_tool is None else has_tool
        extra = [] if own else [(self.root / "scripts/core_snapshot.py", HOST_TOOL, "ro")]
        return self.box(image, "python", OWN_TOOL if own else HOST_TOOL, *args, mounts=mounts + extra)

    # -- what is there ---------------------------------------------------------------------------------
    def need_podman(self) -> None:
        eng = si.engine_of(self.host)
        if not eng or eng[0] != "podman":
            raise Stop("This needs podman and podman-compose (Docker is not supported here). Nothing was changed.")

    def refuse_postgres(self, env: dict[str, str]) -> None:
        paths = [env.get("SW_DB_PATH", ""), os.environ.get("SW_DB_PATH", "")]
        for line in (self.root / "compose.secure.yml").read_text().splitlines():
            paths += [line.split("#")[0].partition(":")[2].strip(" \"'")] if "SW_DB_PATH" in line.split("#")[0] else []
        for c in self.containers(*USING):
            text = self.ask("inspect", "--format", "{{json .Config.Env}}", c["id"])
            paths += [e.partition("=")[2] for e in json.loads(text or "null") or [] if e.startswith("SW_DB_PATH=")]
        if any(re.search(r"postgres(ql)?://", p, re.I) for p in paths):
            raise Stop(POSTGRES)
        if any(p not in ("", DB_PATH) for p in paths):
            raise Stop(f"This server's database is not at {DB_PATH} in its volume, so this command cannot handle it. "
                       "Nothing was changed.")

    def way_out(self, source: Path, image: str | None = None) -> str:
        """How to get a settings file back from the one in a backup. `image`: what it has to name then."""
        copy = source.absolute() / SETTINGS
        try:
            right = image is None or si.image_of(si.pairs(copy.read_text())) == image
        except (OSError, ValueError):
            right = False
        return (f"The settings are in the backup too. Look at what is at {self.env_file}, at the rights of its "
                "folder and at the room on the disk; take away a link or a directory that is there. Then: "
                + quoted("cp", "-fT", copy, self.env_file)
                + ("" if right else f" and write SW_IMAGE={image} into it, in place of another line with that name."))

    def settings(self, backup: bool = False, source: Path | None = None) -> dict[str, str]:
        """Read once, before anything is changed. A backup goes on with lines that are not written plainly. `source`:
        the backup that a rollback goes back to."""
        way = f" {self.way_out(source)}" if source else ""
        try:
            if not self.env_file.exists():
                raise Stop(f"There is no settings file {self.env_file}" + (
                    " (a link to nothing is there)" if self.env_file.is_symlink() else "") + ". Give its path with "
                    "--env-file" + (". Nothing was changed." + way if way else "; for an install made by hand, "
                                    "scripts/signalweave_init.py --no-start writes one and keeps existing secrets. "
                                    "Nothing was changed."))
            if not self.env_file.is_file():
                raise Stop(f"{self.env_file} is not a file. Nothing was changed.{way}")
            text = self.env_file.read_text()
        except UnicodeDecodeError:
            raise Stop(f"{self.env_file} {si.NOT_TEXT} Nothing was changed.{way}") from None
        except OSError as exc:
            raise Stop(f"The settings file {self.env_file} cannot be read: {self.reason_of(exc)} Nothing was "
                       f"changed.{way}") from None
        if odd := si.odd_lines(text):
            why = f"{self.env_file}: {si.Unclear(odd)}"
            if not backup:
                raise Stop(f"{why} Nothing was changed.")
            named = [n for n, line in enumerate(text.split("\n"), 1) if "SW_SECRETS" in line]
            if any(o.opens and any(n > o.line for n in named) for o in odd) or any(
                    o.name == "SW_SECRETS" for o in odd) and not self.only_literal(text):
                raise Stop(f"{why}\nWhere the secrets are cannot be told for sure, so no backup was made. Nothing was "
                           "changed.")
            self.say(f"ATTENTION: {why}\nThe backup goes on, but init, an upgrade and a rollback stop until that is "
                     "corrected.")
        self.env = si.pairs(text)
        return self.env

    def only_literal(self, text: str) -> bool:
        """Whether the secrets are at the path as it is written, and not where compose reads it: an init that did not
        look wrote a path like `/x/my #1`, and the server that it started uses that one."""
        def there(path: str | None) -> bool:
            return path is not None and si.secrets_state(self.root / os.path.expanduser(path)) != "none"
        read = si.by_compose(text).get("SW_SECRETS")
        return read is not None and there(si.pairs(text).get("SW_SECRETS")) and not there(read or "secrets")

    def start_with(self, image: str) -> None:
        """With the settings that were read at the start: somebody can have written anything into the file since, and a
        server that is stopped has to start again all the same."""
        env = self.env | {"SW_IMAGE": image} | self.along.get(image, {})
        if broker := self.brokers.get(image):  # also if the settings do not name it, and never a download
            env |= {si.BROKER_KEY: broker, si.PULL_KEY: "never"}
        self.up({k: v for k, v in env.items() if v is not None})
        self.say_if_edited()

    def say_if_edited(self) -> None:
        try:
            text = self.env_file.read_text()
            odd, now = si.odd_lines(text), si.pairs(text)
            ours = {k: v for k, v in (self.env | self.changed | {"SW_IMAGE": ""}).items() if v is not None}
            line = "was changed while this ran" if odd or now | {"SW_IMAGE": ""} != ours else ""
            if (named := now.get("SW_IMAGE", "")) != self.image_line:
                line = (f"{line or 'was changed while this ran'}, and the next start uses the image it names, "
                        f"{named or si.IMAGE}")
        except (OSError, ValueError):
            odd, line = [], "cannot be read now"
        if line:
            line = (f"ATTENTION: {self.env_file} {line}. The server was started with the settings from before."
                    + (f" {si.Unclear(odd)}" if odd else ""))
        if line and line != self.edited:
            self.say(f"  {line}")
        self.edited = line

    def secrets_dir(self, env: dict[str, str]) -> Path:
        path = self.root / os.path.expanduser(env.get("SW_SECRETS", "secrets"))
        if si.secrets_state(path) == "none":
            raise Stop(f"There are no secrets in {path}, which the settings file names. Nothing was changed.")
        return path

    def an_install(self, backup: bool = False, source: Path | None = None) -> tuple[dict[str, str], Path]:
        self.need_podman()
        env = self.settings(backup, source)
        self.image_line = env.get("SW_IMAGE", "")
        self.expect()
        self.refuse_postgres(env)
        secrets = self.secrets_dir(env)
        if self.ask("volume", "inspect", self.volume) is None:
            raise Stop(f"There is no volume {self.volume}. Is the project name right (--project)? Nothing was changed.")
        self.before, self.named, self.secrets = self.state(), si.image_of(env), secrets
        self.well = tuple(s for s, cid, _, runs in self.before[0] if s in USING and runs and self.health(
            cid) == "healthy")
        self.name_not_used(env)
        return env, secrets

    def expect(self) -> None:
        """For rule 2: what has to be there, as the helper's notes have it. What is still missing then can have been
        taken away on purpose, or be what a cut-off command left. A person is told, and goes on without."""
        if (self.notes / HELPER).exists():
            self.left = journal(self.notes)
            ran = kept(self.notes / RUNNING).get("wanted")
            self.ours = self.left_running() | {s for s in ran if isinstance(s, str)} if isinstance(
                ran, list) else None
            self.known = self.left_running() | (self.ours or set())
        try:
            self.containers()
        except Missing as exc:
            self.missing(exc)
        self.known = {c["service"] for c in self.containers()} - {None}

    def missing(self, exc: Missing) -> None:
        if self.action in ("backup", "upgrade", "prepare") and exc.services & set(USING):
            raise Stop(f"{exc} Nothing was changed. If it was taken away on purpose: python3 scripts/server_helper.py "
                       f"install{self.same_flags()}, then repeat this.")
        self.say(f"  ATTENTION: {exc} It ran before.")
        self.known = {c["service"] for c in exc.rows} - {None}

    def left_running(self) -> set[str]:
        """What ran before the command before this one, if that did not end."""
        ran = self.left.get("ran") if unfinished(self.left) else None
        return {s for s in ran if isinstance(s, str)} if isinstance(ran, list) else set()

    def ran(self) -> set[str]:
        """What has to run in the end, whatever else does: what ran before."""
        return {row[0] for row in (self.before or ([],))[0] if row[3] and row[0]} | self.left_running()

    def sick(self) -> set[str]:
        return {row[0] for row in self.before[0] if row[3] and row[0] in USING} - set(self.well)

    def name_not_used(self, env: dict[str, str]) -> None:
        if line := si.not_used(self.root, env, self.env_file):
            self.say(line.rstrip())

    @contextmanager
    def alone(self, path: Path):
        """Two of these at once, or one and an init, would stop and start the server under each other."""
        if self.held and path == self.env_file:  # by the helper, since before it decided on this command
            yield
            return
        try:
            with si.alone(path):
                yield
        except si.Busy:
            raise Stop(init_secrets.BUSY) from None
        except si.NoLock as exc:
            raise Stop(f"{path} cannot be locked: {exc}. Nothing was changed.") from None

    def current_image(self, env: dict[str, str]) -> tuple[str, str]:
        """(name, id) of the image that runs. The name can have moved to another image since (a rebuild)."""
        wanted, found = si.image_of(env), self.containers("core") or self.containers("api")
        ident = found[0]["image_id"] if found else self.image_id(wanted)
        if not ident:
            raise Stop(f"The image {wanted} is not here. Nothing was changed.")
        return self.name_for(wanted, ident) or ident, ident

    def name_for(self, name: str, ident: str) -> str | None:
        return name if self.image_id(name) == ident else None

    def keep_image(self, name: str, ident: str) -> str:
        """A name for exactly this image, so that going back runs what ran before."""
        if self.name_for(name, ident):
            return name
        if self.known_id(ident) is None:
            raise Stop(f"The image of the earlier version ({name}) is gone. Check out that version's source and use "
                       "`restore` with this backup, in a new project.")
        kept = f"signalweave:kept-{ident[:12]}"
        there = self.known_id(kept)
        if there and there != ident:
            raise Stop(f"Another image has the name {kept}, which the one that ran before needs. If nothing uses it, "
                       f"take the name away, then repeat this: podman untag {kept} {kept}. Nothing was changed.")
        if not there:
            self.change(f"name the image that ran before {kept}", lambda: self.must("tag", ident, kept))
            self.kept_image = not self.dry
        return kept

    def keep_broker(self, name: str, ident: str = "", other: str = "") -> bool:
        """See that the broker's image that a way back needs is here under its name, which has the begin of its id;
        `ident`: all of it, if it is known. False if it is not, and there is an `other` one that the server can keep."""
        begin = ident or BROKER_NAME.fullmatch(name)[1]
        found = self.known_id(name)
        ident = found or self.known_id(begin)
        if not ident or not ident.startswith(begin):
            fault = f"The broker's image {name} is " + (
                "another one than its name says" if found else "not on this machine")
            if other not in ("", name):
                self.say(f"  ATTENTION: {fault}. So the broker stays the newer one, {other}.")
                return False
            if found:
                raise Stop(f"{fault}, and going back needs that name. Nothing was changed. Take the name away from the "
                           "other image, then repeat this. Without another name podman takes that image for one that "
                           f"nobody needs, and a prune would delete it: podman untag {name} {name}")
            raise Stop(f"{fault}, and going back needs it. Nothing was changed. The bundle that this server "
                       "came from brings it back: put this folder on the version of that bundle (git checkout), run "
                       "signalweave_init.py with it, then begin again.")
        if not found:
            self.change(f"name the broker's image that a way back needs {name}", lambda: self.must("tag", ident, name))
            self.kept_image = not self.dry
        return True

    def running_broker(self) -> str:
        """The id of the image that the broker's container has, "" if there is none."""
        return next((c["image_id"] for c in self.containers("mqtt")), "")

    def other_broker(self, name: str | None) -> bool:
        """Whether the broker's container is there and has another image than this one."""
        return bool(name) and any(c["image_id"] != self.image_id(name) for c in self.containers("mqtt"))

    def must(self, *cmd: str, timeout: float = 300) -> str:
        got = self.ask(*cmd, timeout=timeout)
        if got is None:
            raise Stop(f"podman {cmd[0]} failed.")
        return got

    # -- what "as it was" means ------------------------------------------------------------------------
    def state(self) -> tuple[list[tuple], bytes]:
        """The containers, their images, which of them run, and the settings file."""
        return (sorted((c["service"] or "", c["id"], c["image_id"], c["running"]) for c in self.containers()),
                self.env_file.read_bytes())

    def data_files(self, image: str) -> str | None:
        """Which database files the volume holds, to compare: another file, or another content, gives another text."""
        code, text = self.box(image, "python", "-c", FILES, mounts=[(self.volume, "/data", "ro")], timeout=120)
        return text if code == 0 else None

    def moved_on(self, active: dict[str, str]) -> bool:
        """Whether the server is past the point where its containers of before can be started again: they are not all
        there any more, or there are others, or some run now that did not. Podman that does not say counts as yes.
        This looks, and does not go by what a command reported: compose can fail before or after it replaced them."""
        try:
            now = self.state()[0]
        except (Stop, OSError):
            return True
        return [row[:3] for row in now] != [row[:3] for row in self.before[0]] or \
            not active and any(row[3] for row in now if row[0] in USING)

    def as_it_was(self) -> bool | None:
        """None: podman does not say."""
        try:
            return self.before is None or self.state() == self.before and (
                not self.well or self.wait_healthy(self.well, 10))
        except (Stop, OSError):
            return None

    # -- files of the server that a command changes ------------------------------------------------------
    def writing(self, do) -> None:
        """Run `do`, and note each file that it writes, also if it fails: what it wrote itself, not what is there
        afterwards, which can be somebody else's."""
        def note(path, was, made):
            self.wrote[path] = (self.wrote.get(path, (was,))[0], made)
        init_secrets.on_install = note
        try:
            do()
        finally:
            init_secrets.on_install = None

    def put_back(self, target: Path, *, settings: bool = True) -> None:
        """What this command changed in the settings file and the secret files. A file that somebody changed since is
        left alone."""
        for path, (was, made) in sorted(self.wrote.items(), key=lambda w: w[1][0] is not None):  # new ones first: room
            if path == self.env_file and not settings:
                continue
            try:
                if init_secrets.look(path) == made:
                    path.unlink() if was is None else init_secrets.replace(path, *was)
                    with contextlib.suppress(OSError):  # it is back, only not for sure after a power cut
                        sync_dir(path.parent)
                del self.wrote[path]
            except OSError as exc:
                name = SETTINGS if path == self.env_file else f"{SECRETS}/{path.relative_to(self.secrets)}"
                self.trouble(f"{path} could not be put back ({self.reason_of(exc).rstrip('.')}). It is whole, but "
                             "that of the new version. When the cause is gone: " + (
                                 quoted("rm", path) if was is None else quoted("cp", target / name, path)))

    def trouble(self, text: str) -> None:
        self.unwell = f"{self.unwell}\n{text}" if self.unwell else text

    # -- for the helper, if this server has one ----------------------------------------------------------
    def begun(self, stage: str, **more) -> None:
        """Written before the step: after a power cut the helper has to know whether the containers of before can simply
        be started, or this server has to go back first. What a way back goes on with from the command before it stays
        in it: `own` and `newer` (rule 3), `replacing` (rule 4), and how often it was tried."""
        if self.dry or not (self.notes / HELPER).exists() or self.noted.get("stage") == "switching" and all(
                self.noted.get(k) == v for k, v in more.items()):
            return
        if not self.noted and stage == "stopped" and unfinished(self.left):
            return  # a backup does not end what an upgrade before it left
        again = self.noted if self.noted.get("stage") == "switching" else self.left if unfinished(
            self.left) and self.left.get("backup") == more.get("backup") else {}
        note = {"stage": stage, "by": self.by, "asked": self.task, "action": self.action, "boot": self.host.boot(),
                "at": self.host.now().strftime(STAMP), "ran": sorted(self.ran()), "sick": sorted(self.sick()),
                "tries": 0, "along": along(self.root, self.env, WRITTEN),
                **{k: again[k] for k in ("own", "newer", "replacing", "tries") if k in again}, **more}
        before, self.noted = self.noted, note
        try:
            keep(self.notes / JOURNAL, note)
        except OSError as exc:  # it can be there all the same: `over` ends it
            self.noted = before or note
            raise Stop(f"{self.notes / JOURNAL} could not be written: {self.reason_of(exc)} The helper needs "
                       "that after a power cut.") from exc

    def save(self, note: dict) -> bool:
        """Whether the journal says that now, on the disk. On a full one: none says that nothing is left to do."""
        try:
            keep(self.notes / JOURNAL, note)
            return True
        except OSError:
            if unfinished(note):
                return False
        try:
            (self.notes / JOURNAL).unlink(missing_ok=True)
            sync_dir(self.notes)
            return True
        except OSError:
            return False

    def commit(self, what: str, otherwise: str) -> None:
        """The end of rule 1. `what` was seen, and is said to anybody only after this. `otherwise`: what the helper
        would do after the next start of the machine if that cannot be written."""
        self.finished = True
        note = self.noted | {"stage": "ended", "status": 0}
        if self.noted and not self.save(note):
            self.unsaved = note
            raise NeedsPerson(
                f"{what}, but that could not be written to {self.notes / JOURNAL}. AFTER THE NEXT START OF THIS "
                f"MACHINE the helper would {otherwise}. Make room on that disk, then: python3 scripts/server_helper.py "
                f"install{self.same_flags()}")
        self.lost_was_told()

    def over(self, status: int) -> int:
        """How the command ended, for the helper; `commit` was before that if it is done. One that a signal cut off can
        go on after the next start of the machine, which can be where the signal came from."""
        if not self.noted and status == 1:
            self.lost_was_told()
        if not self.noted or self.finished:
            return status
        note = self.noted | {"stage": "ended", "status": status}
        if status == 1 and unfinished(self.left):
            note = self.left  # that is still to be done
        elif status == 1 and (why := self.unseen(self.ran(), None, self.sick(), 10)):
            self.say(f"\nTHE SERVER NEEDS ATTENTION. It is not as it was: {why}. Look at podman ps -a.")
            status = 3
        if status == 3:
            if self.signals.came or self.noted["stage"] == "stopped":  # the helper starts what ran, until it runs
                return status
            note |= {"stage": "person", "status": 3}
        if not self.save(note):
            self.unsaved = note
            if status == 1:
                self.say(f"\nTHE SERVER NEEDS ATTENTION. How this ended could not be written to {self.notes / JOURNAL}."
                         " After the next start of this machine the helper would begin a way back. Make room on that "
                         f"disk, then: python3 scripts/server_helper.py install{self.same_flags()}")
                return 3
        elif note["stage"] == "ended":
            self.lost_was_told()
        return status

    # -- what a snapshot does not have (rule 4) ----------------------------------------------------------
    def note_lost(self, aside: Path, lines: list[str]) -> None:
        write_new(aside / LOST, ("\n".join(lines) + "\n").encode())
        for d in (aside, aside.parent):
            sync_dir(d)

    def tell_lost(self, target: Path) -> None:
        """Of each try of this way back, also one that was cut off. A terminal can be gone, and nobody notices."""
        for path in sorted(target.glob(f"replaced-*/{LOST}")):
            lines = ["THE DATA IS THAT OF THE SNAPSHOT. The data that it replaced, and this list, are in "
                     f"{path.parent}:", *path.read_text(errors="replace").splitlines()]
            before = self.unsaid + getattr(self.out, "failures", 0)
            for line in lines:
                self.say(f"    {line}")
            told = self.unsaid + getattr(self.out, "failures", 0) == before
            if not hasattr(self.out, "failures") and (self.notes / HELPER).exists():
                try:
                    log_to(self.notes / LOG, self.host.now(), "\n".join(lines))
                    told = True
                except OSError:
                    told = False
            if told:
                self.lost.append(path)

    def lost_was_told(self) -> None:
        for path in self.lost:
            with contextlib.suppress(OSError):  # then it is told once more
                path.rename(path.with_name(LOST_TOLD))
        self.lost = []

    # -- stop and start --------------------------------------------------------------------------------
    def stop(self) -> None:
        found = [c["id"] for c in self.containers(*USING)]
        self.touched = True
        if found:
            self.must("stop", "-t", "60", *found, timeout=240)
        if any(c["running"] for c in self.listing(f"volume={self.volume}", self.known & set(USING))):
            raise Stop("Something else still uses the data volume. Stop it first.")

    def active(self) -> dict[str, str]:
        """service -> container id, of those that ran before. They still have to be what podman says now."""
        now, was = ({s: i for s, i, runs in rows if s in USING and runs} for rows in (
            [(c["service"], c["id"], c["running"]) for c in self.containers()],
            [(row[0], row[1], row[3]) for row in self.before[0]]))
        if now != was:
            raise Stop("Core or the dashboard was started or stopped while this ran. Nothing was changed. Repeat it.")
        return was

    def start(self, active: dict[str, str]) -> bool:
        """Takes the ids from before the stop, so that nothing has to be asked first."""
        for again in (True, True, False):
            if self.ask("start", *active.values(), timeout=300) is not None:
                return self.wait_healthy(tuple(active), self.wait_s)
            if again:
                self.host.sleep(5)
        return False

    def profile(self) -> str:
        """With an edge in the same stack or not, as it was before this command: a start that failed can have left the
        edge out, and a cut-off compose the containers that it had not made yet. So the helper's notes say it first,
        and in a rollback the backup (`rollback` sets it), then the containers. If core and the dashboard have none (the
        stack was taken down), the newest backup says it, or else the volume that only a stack with an edge has."""
        if self.kind is None:
            there = {row[0] for row in (self.before or ([],))[0]}
            if "edge" in there | self.ran():
                self.kind = "full"
            else:
                self.kind = "server" if there & set(USING) else self.recorded or (
                    "full" if self.ask("volume", "inspect", f"{self.project}_edge-data") is not None else "server")
        return self.kind

    def needed(self, profile: str | None = None) -> set[str]:
        """The services that have to run in the end: those of the profile, if it is given or the stack was taken down;
        else those that ran before, or all that were there if the whole server was stopped."""
        rows = (self.before or ([],))[0]
        if profile or not {row[0] for row in rows} & set(USING):
            return {*USING, "mqtt", *(["edge"] if (profile or self.profile()) == "full" else [])}
        stopped = not any(row[3] for row in rows if row[0] in USING)
        gone = {"mqtt", *(["edge"] if self.kind == "full" else [])} - {row[0] for row in rows}
        return {*USING, *(({row[0] for row in rows if row[3] or stopped} | self.ran() | gone) & {"mqtt", "edge"})}

    def absent(self, services: set[str], *, running: bool = True) -> str:
        """Which of them have no container (that runs), as text. Compose starts what it can and goes on."""
        there = {c["service"] for c in self.containers() if c["running"] or not running}
        return " and ".join(sorted(services - there))

    def compose_line(self, profile: str) -> str:
        """The compose command for a person to type, up to the action."""
        return (f"podman-compose --env-file {quoted(self.env_file)} -p {self.project} -f compose.secure.yml --profile "
                f"{profile}")

    def start_line(self, profile: str) -> str:
        """Compose alone would build an image that is missing, which downloads."""
        never = self.bundled or self.env.get(si.PULL_KEY) == "never"
        return f"{self.broker_word()}{self.compose_line(profile)} up -d" + " --no-build" * bool(never)

    def broker_word(self) -> str:
        """For that line: compose would download the broker of this folder with the server stopped."""
        return f"{si.BROKER_KEY}={name} " if (name := self.left_broker()) else ""

    def pin(self) -> tuple[str, str]:
        """The broker that this folder names and its id. Empty if that is a person's own one, or cannot be read."""
        try:
            return si.broker_pin(self.root)
        except (ValueError, OSError):
            return "", ""

    def have_broker(self, otherwise: str) -> None:
        """The broker of this folder, that compose will take: here, or got before anything is stopped."""
        pinned, _ = self.pin()
        if not pinned or self.known_id(pinned):
            return

        def get():
            fine = si.fetch_image(self.host, "podman", pinned)
            self.signals.check()
            if not fine:
                raise Stop(f"The broker that this folder names could not be downloaded: {pinned}. Nothing was changed"
                           + ", but an image was built or named" * self.kept_image + f". Without internet: {otherwise}")
        self.change(f"download the broker that this folder names, {pinned}", get)

    def left_broker(self) -> str:
        """The name of the broker that this server had, if its settings name none and this folder names another one.
        Only an upgrade from a bundle gives a broker that name, so other servers have none."""
        if not self.env or (self.env | self.changed).get(si.BROKER_KEY):
            return ""
        with contextlib.suppress(Stop, ValueError, OSError), self.signals.held():
            ident = self.broker_before or self.running_broker()
            name = LOCAL_BROKER + ident[:12]
            if ident and self.image_id(name) == ident and self.image_id(si.broker_pin(self.root)[0]) != ident:
                return name
        return ""

    def local(self, name: str) -> str:
        """For a server that may not download, a name that no registry answers to: podman would ask one if the image
        went away between the last look and the start."""
        full = f"localhost/{name}"
        return full if self.bundled and "/" not in name and self.image_id(full) == self.image_id(name) else name

    def chosen(self, name: str) -> str:
        """The name that is started and written to the settings, before anything is stopped. An unclear answer stops
        every server here. Init refuses a server from a bundle whose image is another one than its name says, so that is
        refused here too. The way back after an upgrade that failed does not ask again: a server that is down is worse,
        its image was looked at here, and `go_back` compares the id of what runs then."""
        name = self.local(name)
        state, why = self.startable(name)
        if self.from_bundle and (state == "other" or state == "gone" and not self.dry):  # a dry run makes none
            raise Stop(f"{BUNDLED} But {why}. " + (self.bundled or "Nothing was changed." if state == "gone" else
                       "Nothing was changed. If you want that image all the same, take the name away and repeat this "
                       "at once, and it gets a name of its own. Until then podman takes it for one that nobody needs, "
                       f"and a prune would delete it: podman untag {name} {name}"))
        return name

    def startable(self, name: str) -> tuple[str, str]:
        state, why = si.startable(self.host, "podman", name)
        if state == "unclear":
            self.signals.check()
            raise Stop(f"{why}. Nothing was changed" + ", but an image was built or named." * self.kept_image
                       + "." * (not self.kept_image))
        return state, why

    def up(self, env: dict[str, str], *extra: str) -> bool:
        """Whether compose says that it worked. With a start this is no proof either way: a version that never gets
        healthy keeps it waiting, and containers that it could not replace may run on. So the caller has to look at
        the health, at the image (`other_image`) and for what is missing (`absent`)."""
        full = (env.get("_profile") or self.profile()) == "full"
        self.known = set()  # compose takes them all away and makes new ones, one by one
        env = {k: v for k, v in env.items() if k != "_profile"} | {"SW_IMAGE": si.image_of(env)}
        got = self.run(["podman-compose", "--env-file", os.devnull, "-p", self.project, "-f",
                        str(self.root / "compose.secure.yml"), "--profile", "full" if full else "server",
                        "up", "-d", "--no-build", *extra],
                       timeout=self.wait_s, env=env, cwd=self.root)
        return got is not None and got[0] == 0

    def other_image(self, ident: str | None) -> bool:
        """Whether core, the dashboard or an edge beside them has a container of another image than this one, or core
        or the dashboard none at all."""
        found = self.containers(*USING, "edge")
        return not {c["service"] for c in found} >= set(USING) or any(c["image_id"] != ident for c in found)

    # -- backup ----------------------------------------------------------------------------------------
    def read_secrets(self, secrets: Path) -> list[tuple[str, int, bytes]]:
        """(relative path, mode, content) of every file. A link is refused, not left out in silence."""
        out = []
        for path in sorted(secrets.rglob("*")):
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise Stop("The secrets directory holds a link or a special file. Replace it with a plain file (or "
                           "move it elsewhere) and run this again. Nothing was changed.")
            out.append((str(path.relative_to(secrets)), stat.S_IMODE(info.st_mode), path.read_bytes()))
        return out

    @staticmethod
    def room_for(info: dict) -> int:
        """Two copies of both databases: the one that stays, and a working copy of the snapshot tool."""
        return 2 * info["all"] + 64 * 1024 ** 2

    def need_space(self, place: Path, need: int, advice: str, so_far: str = "Nothing was changed.") -> None:
        free = self.host.free_bytes(si.nearest_existing(place))
        if free is None or free < need:
            raise Stop(f"Not enough free space at {place}: this needs {need // 1024 ** 2 + 1} MiB. {advice} "
                       f"{so_far}")

    def drop_copy(self, left: Path) -> None:
        """Remove what a killed copy left: it can hold single taps of a count check, which no copy may keep
        (ADR-0030). One in use stays: the snapshot tool holds a lock on it (`staging` in core_snapshot.py), and one just
        made may be about to."""
        def remove():
            try:
                fd = os.open(left, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    if time.time() - os.fstat(fd).st_mtime >= 5:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        shutil.rmtree(left)
                finally:
                    os.close(fd)
            except OSError:
                pass  # said below
            if os.path.lexists(left):
                self.say(f"    It is still there, in use or not removable: {left}. Remove it within a day: it can hold "
                         "single taps of a count check.")
        self.change(f"remove an unfinished copy, unless a run is using it: {left}", remove)

    def new_backup_dir(self, parent: Path, need: int) -> Path:
        parent = parent.absolute()
        above = si.nearest_existing(parent)
        target = parent / f"{self.project}-{self.stamp}"
        if re.search(r"[:\n]", str(target)):
            raise Stop("The path of the backup must not contain a colon or a line break. Nothing was changed.")
        for old in sorted(parent.glob(f"{self.project}-*")) if parent.is_dir() else []:
            # not of another project whose name begins the same: its run would not be stopped by `alone`
            if not old.is_dir() or not re.fullmatch(r"\d{8}T\d{6}Z", old.name[len(self.project) + 1:]):
                continue
            if not (old / MANIFEST).exists():
                self.say(f"  Left by an interrupted run, not a usable backup: {old} (it can hold events and secrets; "
                         "remove it if no other backup is running)")
            for left in sorted(old.glob("**/.sw-copy-*")):  # also of a check that a rollback was killed in
                self.drop_copy(left)
        self.need_space(parent, need, "Give another place with --to.", "No backup was made.")

        def make():
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                target.mkdir(mode=0o700)
            except FileExistsError:
                raise Stop(f"{target} exists already, and a backup is never overwritten. Nothing was "
                           "changed.") from None
            try:
                for d in target.parents:  # also those that were just made
                    sync_dir(d)
                    if d == above:
                        break
            except OSError:
                target.rmdir()
                raise
        self.change(f"make the private directory {target}", make)
        return target

    def copy_out(self, image: str, target: Path) -> dict:
        """The two databases, with the server stopped. `recover` also takes in a journal that a killed core left."""
        found = {}
        for name, extra in ((CORE, []), (ACCOUNTS, ["--accounts"])):
            code, text = self.tool(image, "recover", f"/data/{name}", f"/backup/{name}", *extra,
                                   mounts=[(self.volume, "/data", "ro"), (target, "/backup", "rw")])
            found |= self.counts(name, code, text)
        return found

    def counts(self, name: str, code: int, text: str) -> dict:
        m = re.search(r"^(\d+) accounts, (\d+) admin" if name == ACCOUNTS else r"^(\d+) events, audit tail (\w+)",
                      text, re.M)
        if code or not m:
            raise Stop(f"The copy of the {'accounts' if name == ACCOUNTS else 'events'} was not made: "
                       f"{self.reason(text)}")
        return {"accounts": int(m[1]), "admins": int(m[2])} if name == ACCOUNTS else \
            {"events": int(m[1]), "audit_tail": m[2]}

    @staticmethod
    def reason(text: str) -> str:
        """Only the snapshot tool's own fixed sentences; anything else stays out of the output."""
        lines = [ln for ln in text.splitlines() if re.match(r"(Refused|Snapshot failed|INCOMPLETE)\b", ln)]
        return " ".join(lines) or "the snapshot tool did not run."

    def take(self, env: dict[str, str], secrets: Path, parent: Path, *, then=None):
        """Make a backup. Without `then` the server is started again at once. With it, `then(directory, manifest)` runs
        while they are still stopped, and has to start them. Whatever fails before that: the
        unfinished copy is removed and the server started again."""
        image, ident = self.current_image(env)
        info = self.probe(image)
        if not info["core"]:
            raise Stop("There is no database in the volume yet, so there is nothing to back up. Nothing was changed.")
        files = self.read_secrets(secrets)
        active, profile, version = self.active(), self.profile(), self.image_version(ident) or ""
        broker = self.running_broker()
        target = self.new_backup_dir(parent, self.room_for(info))
        manifest = {"format": FORMAT, "created": self.stamp, "project": self.project, "image": image,
                    "image_id": ident, "schema": info["schema"], "profile": profile,
                    "version": version, "broker": broker, "paths": paths_in_secrets(env, self.root)}
        if self.by:  # the helper counts its own, because nobody looks when the dashboard makes one
            manifest["by"] = "helper"
        complete = stopped = False
        try:
            def keep_files():
                (target / SECRETS).mkdir(mode=0o700)
                for name, _, data in files:
                    make_dirs(target / SECRETS, Path(name).parent, 0o700)
                    write_new(target / SECRETS / name, data)
                write_new(target / SETTINGS, self.env_file.read_bytes())
            self.change(f"copy {len(files)} secret files and the settings file", keep_files)
            self.begun("stopped")
            stopped = True
            self.change("stop core and the dashboard (the broker keeps running; nodes keep what is not confirmed)",
                        lambda: self.signals.whole(self.stop))
            manifest |= self.change("copy the events and the accounts in a container without network",
                                    lambda: self.copy_out(image, target), {"events": 0, "accounts": 0})
            if not then:
                with self.signals.held():
                    self.start_again(active)  # if it is not well, the copy may be the more useful: finish that first
                    stopped = False
                self.signals.check()
            self.change("check the copies", lambda: self.check_copy(image, target, manifest))

            def finish():
                names = [(SETTINGS, 0o600), (CORE, 0o600), (ACCOUNTS, 0o600)]
                names += [(f"{SECRETS}/{n}", mode) for n, mode, _ in files]
                manifest["files"] = {n: {"sha256": sha256(target / n), "mode": mode} for n, mode in names}
                write_new(target / MANIFEST, (json.dumps(manifest, indent=1) + "\n").encode())
                for d in {target / p for n in manifest["files"] for p in Path(n).parents} | {target.parent}:
                    sync_dir(d)
            self.change(f"write {MANIFEST}, which marks the backup as complete", finish)
            complete = True
        except BaseException as exc:
            with self.signals.held():
                self.say_failed(exc)
                if not complete and not self.dry:
                    shutil.rmtree(target, ignore_errors=True)
                    self.say("  The unfinished backup was removed." if not os.path.lexists(target) else
                             f"  The unfinished backup could not be removed: {target}. It can hold events and keys, "
                             "and is not usable: remove it.")
                if stopped:
                    self.start_again(active)
            raise
        if self.unwell:
            raise NeedsPerson(f"The backup is complete: {target}")
        if then:
            then(target, manifest)
        return target, manifest

    def start_again(self, active: dict[str, str]) -> None:
        """If they do not get healthy, `unwell` says so, and the command ends with that whatever else happens."""
        def start():  # asks podman, so not before the start
            return f"o start them, in the source tree: {self.start_line(self.profile())}"
        if not active:
            self.say(f"  Core and the dashboard were not running before, and are left stopped. T{start()}")
        elif not self.change("start core and the dashboard again and wait until they are healthy",
                             lambda: self.start(active), True):
            self.trouble(f"Core and the dashboard were started again but are not healthy after {self.wait_s:.0f} "
                         "seconds. Look at: podman ps -a, and podman logs of the core and api containers. When the "
                         f"cause is gone: t{start()}")

    def say_failed(self, exc: BaseException) -> None:
        if isinstance(exc, Exception):
            self.say(f"  Failed: {self.reason_of(exc)}")

    @staticmethod
    def reason_of(exc: Exception) -> str:
        """The text of an OSError can name a path below the secrets directory, that of others anything."""
        return str(exc) if isinstance(exc, Stop | NeedsPerson | si.Unclear) else type(exc).__name__ + (
            f" ({exc.strerror})" if isinstance(exc, OSError) else "") + "."

    def check_copy(self, image: str, target: Path, manifest: dict) -> None:
        for name, extra in ((CORE, []), (ACCOUNTS, ["--accounts"])):
            path = target / name
            info = path.stat()
            if stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid():
                raise Stop("The copies did not get private permissions. This needs rootless podman.")
            code, text = self.tool(image, "verify", f"/backup/{name}", *extra, mounts=[(target, "/backup", "ro")])
            got = self.counts(name, code, text)
            if any(manifest[k] != v for k, v in got.items()):
                raise Stop("A copy changed after it was made. Check the disk.")

    def backup(self, parent: Path) -> int:
        env, secrets = self.an_install(backup=True)
        with self.alone(secrets):
            self.say(f"Backup of the project {self.project}:")
            target, manifest = self.take(env, secrets, parent)
        if self.dry:
            self.say("Dry run: nothing was changed.")
            return 0
        with self.signals.held():  # the backup is there, and stays
            why = self.unseen(self.ran(), None, self.sick(), 10)
        if why:
            raise NeedsPerson(f"The backup is complete: {target}\nBut the server does not run as before: {why}. Look "
                              f"at podman ps -a. To start it, in the source tree: {self.start_line(self.profile())}")
        self.commit(f"The backup is complete, in {target}", "take it for cut off, and start what ran before")
        self.say(f"\nBackup complete: {target}\n  {manifest['events']} events, {manifest['accounts']} accounts, "
                 f"{len(manifest['files']) - 3} secret files.\n  It holds personal data and every key of this server. "
                 "Keep it encrypted and on another disk, and remove old ones on schedule: deletions do not reach them.")
        if version := FROM_COMMIT.fullmatch(manifest["version"]):
            self.say(f"  A restore without internet also needs a bundle of version {version[1]}, or of a newer one: "
                     "keep one beside it.")
        return 0

    # -- upgrade and the way back ----------------------------------------------------------------------
    def nothing_to_download(self, env: dict[str, str], instead: str) -> None:
        """Compose stops what runs before it finds out that an image is missing. So a server from a bundle, which
        downloads nothing, is refused here if its broker is gone or another one. The server image: `chosen`."""
        self.bundled = instead if env.get(si.PULL_KEY) == "never" else ""
        self.from_bundle |= bool(self.bundled)
        self.broker_here(env, instead)

    def broker_here(self, env: dict[str, str], instead: str) -> None:
        try:
            faults = si.unusable(self.host, "podman", env, self.root)
        except si.NoAnswer as exc:
            self.signals.check()
            raise Stop(f"{exc} Nothing was changed.") from None
        if faults:
            raise Stop(f"{BUNDLED} But {'; '.join(faults)}. {instead}")

    def look_into(self, bundle: Path, secrets: Path, same: bool = False) -> si.Config:
        """What is to be loaded from this bundle, after everything that speaks against it was looked for. `same`: its
        version runs already, so the image that was built here for that may have the name."""
        self.say("Checking the bundle (this reads all of it)...")
        cfg = si.Config(secrets, root=self.root, project=self.project, bundle=bundle, update=True)
        got = si.bundle_check(self.host, cfg, ("podman", []))
        self.signals.check()
        if got.status != "pass" and not (same and got.case == "name_taken"):
            raise Stop(f"{got.text} {got.detail}\n{got.fix} Nothing was changed.")
        if got.status == "pass":
            self.say(f"  {got.text} {got.detail}.")
        self.from_bundle, self.bundled = True, "Nothing was changed."
        return cfg

    def older_than_bundle(self, version: str, what: str) -> None:
        """Stop unless this version is in the history of this folder, which is that of the bundle: an older server
        must never get the data of a newer one. The schema alone does not tell, not every change of the data has one."""
        found = FROM_COMMIT.fullmatch(version)
        if not found:
            raise Stop(f"{what} does not say from which commit it was made, so it is not known whether the bundle is "
                       "newer, and an older version must not get its data. Nothing was changed.")
        got = self.run(["git", "-C", str(self.root), "merge-base", "--is-ancestor", found[2], "HEAD"])
        if not got or got[0] not in (0, 1, 128):
            raise Stop("git did not say whether the bundle is newer. Nothing was changed.")
        if got[0]:
            self.not_shallow(version)
            raise Stop(f"{what} is version {version}, and that is not in the history of the bundle: the bundle is "
                       "older, or from another line of the source. An older version must not get this data. Use a "
                       "bundle made from that version or a newer one. Nothing was changed.")

    def not_shallow(self, version: str) -> None:
        got = self.run(["git", "-C", str(self.root), "rev-parse", "--is-shallow-repository"])
        if got and got[1].strip() == "true":
            raise Stop("This folder is a shallow clone: git has only a part of the history, so it is not known what is "
                       f"newer than version {version}. With internet: git fetch --unshallow. Without: git clone the "
                       "source.bundle of the bundle into a new folder, and repeat this there, with --env-file for "
                       "this server's settings file. Nothing was changed.")

    def not_backwards(self, new: str, ident: str) -> None:
        """On a server from a bundle nor does --image, or this folder put back on an older version, lead to an older
        server, or to one of another line: `rollback` does, and looks after the data. What git does not know is left to
        the schema."""
        versions = [FROM_COMMIT.fullmatch(self.image_version(name) or "") for name in (new, ident)]
        if all(versions) and versions[0][2] != versions[1][2]:
            got = self.run(["git", "-C", str(self.root), "merge-base", "--is-ancestor", versions[1][2],
                            versions[0][2]])
            if not got or got[0] not in (0, 1, 128):
                raise Stop("git did not say whether that version is older. Nothing was changed.")
            if got[0] == 1:
                self.not_shallow(versions[1][1])
                raise Stop(f"{new} is older than what runs, version {versions[1][1]}, or from another line of the "
                           "source. Such a version must not get this data. To go back: `rollback` with the backup of "
                           "an upgrade. Nothing was changed.")
        self.knows_schema(new, self.probe(ident)["schema"], "the server that runs", True, "Nothing was changed.")

    def load(self, cfg: si.Config) -> str:
        """The images of the bundle into podman; the name of the server's. It only adds, and takes no name away."""
        def do():
            self.kept_image = True
            with self.signals.held():
                fine = si.load_images(self.host, cfg, self.out)
            self.signals.check()
            if not fine:
                raise Stop("The images of the bundle were not loaded. The server was not changed.")
        self.change("load the images of the bundle, if they are not here: "
                    + ", ".join(name for *_, name in cfg.load), do)
        return cfg.load[0][2]

    def knows_schema(self, image: str, schema: int, what: str, data: bool, rest: str = "The images were loaded, "
                     "nothing else was changed.") -> None:
        if not self.dry and self.probe(image, data)["schema"] < schema:
            raise Stop(f"{image} knows only an older form of the database than {what} has. Use a newer version. {rest}")

    def init_line(self, *flags) -> str:
        return quoted("python3", "scripts/signalweave_init.py", *flags, "--env-file", self.env_file, "--secrets",
                      self.secrets, "--project", self.project, *["--stack", "full"] * (self.profile() == "full"))

    def go_online(self) -> str:
        return (f"Nothing was changed. With internet: {self.init_line('--online')}, then repeat this. If that asks "
                "for a lost server image first, do what it says.")

    def build(self) -> str:
        version = si.source_version(self.host, self.root)
        image = f"signalweave:{version}"
        state, _ = self.startable(image)
        there = state != "gone"  # only a clean commit gets the same name twice
        if state == "fits":
            self.say(f"  The image {image} was built before and is used.")
            return image
        if there:  # the cache can be the reason
            self.say(f"  There is an image {image}, but it says that it is another version. It is built anew.")
        if self.bundled:
            raise Stop(f"There is no image of this source tree. {BUNDLED} {self.bundled}")

        def do():
            got = self.run(["podman", "build", "-t", image, *(["--no-cache"] if there else []), "--build-arg",
                            f"SW_VERSION={version}", "-f", "infrastructure/docker/Dockerfile.python", "."],
                           timeout=3600, cwd=self.root)
            if not got or got[0] != 0:
                raise Stop("The image could not be built. Nothing was changed. To see why: podman build -f "
                           "infrastructure/docker/Dockerfile.python .")
            if self.image_version(image) != version:
                raise Stop("The image that was built does not carry the version of this source. Nothing was changed.")
            self.kept_image = True
        self.change(f"build {image} from this source tree, while the server keeps running (needs the network the first "
                    "time)", do)
        return image

    def given_image(self, name: str) -> str:
        state, why = self.startable(name) if IMAGE_RE.fullmatch(name) else ("gone", "")
        if state == "gone":
            raise Stop("The image given with --image is not on this machine, and none is pulled. Nothing was changed.")
        if state == "other":
            raise Stop(f"The image given with --image cannot be used: {why}. Nothing was changed.")
        return name

    def why_unhealthy(self, image: str) -> str | None:
        """None if the server runs `image`, is healthy and says so itself."""
        broker = self.brokers.get(image)
        if not self.wait_healthy(USING + ("mqtt",) * bool(broker), self.wait_s):
            return (f"core{', the broker' * bool(broker)} or the dashboard did not get healthy in {self.wait_s:.0f} "
                    "seconds")
        if self.other_image(self.image_id(image)) or self.other_broker(broker):
            return "the containers do not run the new image"
        if missing := self.unseen(self.needed(), self.image_id(image)):
            return missing
        says, expected = self.running_version(), self.image_version(image)
        if says is None:
            return "the dashboard service does not answer the version question"
        if says != (expected or "-"):
            return "the dashboard service reports another version"
        return None

    def same_broker(self, bundle: Path, env: dict[str, str]) -> None:
        """Whether the broker is in order too on a server that runs the version of the bundle already."""
        named, ident = env.get(si.BROKER_KEY), si.broker_pin(self.root)[1]
        wanted, runs = LOCAL_BROKER + ident[:12], self.running_broker()
        if env.get(si.PULL_KEY) != "never":
            self.say("  Starts of this server may still download, as one that was installed with internet: its "
                     "settings do not have SW_PULL=never. The bundle of the version that runs already does not change "
                     "that, the upgrade from a newer one does.")
        if not runs:
            fault = "has no container"
        elif runs != ident or named not in (None, "", wanted):
            fault = "has another image than this version"
        elif self.other_broker(named):
            fault = f"has an image that does not have the name {named} any more"
        elif not self.wait_healthy(("mqtt",), 10):
            fault = "is not healthy"
        else:
            return
        way = "in the source tree: " + self.start_line(self.profile()) + " --force-recreate"
        if not named and runs not in ("", ident):
            way = "with internet: " + self.init_line("--online")
        elif named and self.known_id(wanted) != ident:
            way = self.init_line("--bundle", bundle.absolute())
        if named not in (None, "", wanted):
            way = f"write SW_BROKER_IMAGE={wanted} into {self.env_file}, then {way}"
        raise Stop(f"The server already runs this version, but its broker {fault}. Nothing was changed. To mend it: "
                   f"{way}")

    def from_the_bundle(self, bundle: Path, parent: Path | None, env: dict[str, str], secrets: Path) -> \
            tuple[str, str, dict[str, str | None]]:
        """The server image to upgrade to, which is loaded, and for the way back the broker's image and the settings
        that belong to it. `parent` is where the backup goes, or None if no backup is made now. A broker without a name
        of its own here, because the settings name none, gets one: this folder can name a newer one already, and what
        goes back may not depend on a download."""
        named, before = env.get(si.BROKER_KEY), {k: env.get(k) for k in (si.BROKER_KEY, si.PULL_KEY)}
        if named and not BROKER_NAME.fullmatch(named):
            raise Stop(f"{self.env_file} names a broker that no bundle brought, SW_BROKER_IMAGE={named}. An upgrade "
                       "from a bundle would replace it. If that is meant, take the line out. Nothing was changed.")
        old, ident = self.current_image(env)
        version = self.image_version(ident) or ""
        same = version == si.source_version(self.host, self.root)
        cfg = self.look_into(bundle, secrets, same)
        if same:
            self.same_broker(bundle, env)
            return old, "", {}
        self.older_than_bundle(version, "The server that runs")
        if parent:
            self.need_space(parent, self.room_for(self.probe(old)), "Give another place with --to.")
        ran = "" if named else self.running_broker()
        if not named and not ran:
            raise Stop("The broker has no container, so it is not known which one to go back to. Nothing was changed. "
                       f"T{self.way_to_start(env, True)}")
        broker = named or LOCAL_BROKER + ran[:12]
        self.keep_broker(broker, ran)
        self.broker_before = ran
        new = self.chosen(self.load(cfg))
        self.knows_schema(new, self.probe(old)["schema"], "the server that runs", True)
        self.along[new] = {k: v for k, v in cfg.pins.items() if k != si.IMAGE_KEY}
        self.brokers[new] = self.along[new][si.BROKER_KEY]
        if before[si.PULL_KEY] != "never":  # it goes back to a server that may download, with such a one's names
            self.from_bundle, self.bundled = False, ""
        return new, broker, before

    def as_prepared(self, ready: dict, env: dict[str, str]) -> tuple[str, str, dict[str, str | None]]:
        """As `from_the_bundle`, for a version that `prepare --bundle` loaded: nothing is read from a bundle. The note
        is this account's own; all the same what it names is looked at again, before anything is stopped."""
        image, name = str(ready.get("image")), str(ready.get("broker"))
        before = {k: env.get(k) for k in (si.BROKER_KEY, si.PULL_KEY)}
        _, ident = self.current_image(env)
        if ident == ready.get("image_id") == self.image_id(image):
            return image, "", {}
        if ready.get("root") != str(self.root) or ready.get("from") != ident or ready.get("along") != along(
                self.root, env):
            raise Stop("The folder, the settings or the version that runs were changed since this version was "
                       "prepared. Run `prepare --bundle` again. Nothing was changed.")
        new = self.chosen(self.given_image(image))
        if self.image_id(image) != ready.get("image_id"):
            raise Stop(f"{image} is not the image that was prepared any more: another one has its name. Run `prepare "
                       "--bundle` again. Nothing was changed.")
        self.have_prepared_broker(name, str(ready.get("broker_id")))
        named = env.get(si.BROKER_KEY)
        if named and not BROKER_NAME.fullmatch(named):
            raise Stop(f"{self.env_file} names a broker that no bundle brought, SW_BROKER_IMAGE={named}. Nothing was "
                       "changed.")
        ran = "" if named else self.running_broker()
        if not named and not ran:
            raise Stop("The broker has no container, so it is not known which one to go back to. Nothing was changed.")
        broker = named or LOCAL_BROKER + ran[:12]
        self.keep_broker(broker, ran)
        self.broker_before = ran
        self.along[new] = {si.BROKER_KEY: name, si.PULL_KEY: "never"}
        self.brokers[new] = name
        self.from_bundle, self.bundled = (True, "Nothing was changed.") if before[si.PULL_KEY] == "never" else (
            False, "")
        return new, broker, before

    def have_prepared_broker(self, name: str, ident: str) -> None:
        if not BROKER_NAME.fullmatch(name) or self.known_id(name) != ident:
            raise Stop("The broker of the prepared version is not on this machine any more, or is another one. Run "
                       "`prepare --bundle` again. Nothing was changed.")

    def upgrade(self, parent: Path, image: str | None, bundle: Path | None = None) -> int:
        env, secrets = self.an_install()
        with self.alone(secrets):
            found = {c["service"]: c for c in self.containers(*USING)}
            if set(found) != set(USING) or not all(self.health(c["id"]) == "healthy" for c in found.values()):
                raise Stop("Core and the dashboard are not both running and healthy, so a failed upgrade could not be "
                           "told from a server that was broken before. Nothing was changed. "
                           + self.how_to_go_on(parent, env, bool(bundle)))
            if len({c["image_id"] for c in self.containers(*USING, "edge") if c["running"]}) > 1:
                raise Stop("The containers of this server run different images, so there is no one version to go back "
                           "to. Nothing was changed. " + self.how_to_go_on(parent, env, bool(bundle)))
            if isinstance(self.left.get("backup"), str) and not self.dry:
                self.tell_lost(Path(self.left["backup"]))
                self.lost_was_told()
            self.left = {}  # one version, and healthy: what was cut off before is settled
            ready = kept(self.notes / PREPARED) if image and not bundle else {}
            if not ready.get("broker") or ready.get("image") != image:
                ready = {}
            if not bundle and not ready:
                self.nothing_to_download(env, self.go_online() + " Without internet: repeat this with --bundle and "
                                         "the folder of the bundle of this version.")
            self.say(f"Upgrade of the project {self.project}:")
            if bundle:
                new, broker, before = self.from_the_bundle(bundle, parent, env, secrets)
            elif ready:
                new, broker, before = self.as_prepared(ready, env)
            else:  # after going back from a bundle's version: back to that broker again, if need be
                broker, before = self.left_broker(), {k: env.get(k) for k in (si.BROKER_KEY, si.PULL_KEY)}
                new = self.chosen(self.given_image(image) if image else self.build())
            old, old_id = self.current_image(env)
            if self.image_id(new) == old_id:
                self.say(f"The server already runs {new}. Nothing was changed.")
                if self.image_id(si.image_of(env)) != old_id:
                    self.say(f"But {self.env_file} names {si.image_of(env)}, which is another image or none, and the "
                             f"next start uses that. Write SW_IMAGE={new} there.")
                if hint := self.not_running():
                    self.say(hint)
                return 0
            if self.from_bundle and not bundle:
                self.not_backwards(new, old_id)
            if not bundle and not ready and not env.get(si.BROKER_KEY):
                self.have_broker("`upgrade --bundle` with the folder of the bundle of this version.")
            if not self.dry or self.image_id(new) is not None:
                self.probe(new)
            old = self.chosen(self.keep_image(si.image_of(env) if old == old_id else old, old_id))
            if broker:
                self.along[old], self.brokers[old] = before, broker
            active = {service: c["id"] for service, c in found.items()}
            newest = self.newest_backup(parent)
            self.recorded = newest[1].get("profile") if newest else None
            result: list[int] = []

            def switch(target: Path, manifest: dict) -> None:
                result.append(self.switch(target, manifest, secrets, old, new, active))
            self.take(env | {"SW_IMAGE": old}, secrets, parent, then=switch)
        if self.dry:
            self.say("Dry run: nothing was changed.")
        elif result[0] == 0 and (hint := self.not_running()):
            self.say(hint)
        return result[0]

    def make_ready(self, bundle: Path | None = None) -> int:
        """Build the image of this source tree beside the server that runs, or load the images of a bundle of it, look
        at it, and note its id with the checksums of what an upgrade takes from this folder. That is all that the
        dashboard can switch to."""
        env, secrets = self.an_install()
        with self.alone(secrets):
            if env.get(si.PULL_KEY) == "never" and not bundle:
                raise Stop(f"{BUNDLED} With the bundle of the new version: `prepare --bundle DIR`. Nothing was "
                           "changed.")
            self.say(f"Preparing a version for the project {self.project}:")
            if bundle:  # this also gives the broker that runs a name of its own, for the way back
                new, _, _ = self.from_the_bundle(bundle, None, env, secrets)
            else:
                new = self.chosen(self.build())
            _, old_id = self.current_image(env)
            if self.dry:
                self.say("Dry run: nothing was changed.")
                return 0
            ident, version = self.image_id(new), self.image_version(new)
            if ident == old_id:
                self.say(f"The server already runs {new}. Nothing was prepared.")
                return 0
            self.not_backwards(new, old_id)
            if not self.probe(new)["tool"]:
                raise Stop(f"{new} has no snapshot tool, so it is no version that can be prepared.")
            if not bundle and not env.get(si.BROKER_KEY):  # a click downloads nothing
                self.have_broker("`upgrade --bundle` with the folder of the bundle of this version.")
            note = {"image": new, "image_id": ident, "version": version, "from": old_id, "root": str(self.root),
                    "along": along(self.root, env)}
            if bundle:  # `after`: what `along` says once the switch has written the settings
                name, pins = self.brokers[new], self.along[new]
                note |= {"broker": name, "broker_id": self.image_id(name), "after": along(self.root, env | pins)}
            before = kept(self.notes / PREPARED)
            if {k: before.get(k) for k in (*note, "broker")} != {"broker": None} | note:
                self.notes.mkdir(mode=0o700, parents=True, exist_ok=True)
                keep(self.notes / PREPARED, note | {"offer": random_names.token_hex(16), "made": self.stamp})
        self.say(f"\nPrepared: version {version}, as {new}. The server runs on as it was.\n  If this folder or the "
                 "settings file is changed before the switch, prepare it again.\n  To switch: " + (
                     "Admin, Server, in the dashboard." if kept(self.notes / HELPER).get("updates") is True else
                     f"python3 scripts/server_upkeep.py upgrade --image {new}{self.same_flags()}\n  To do that in the "
                     f"dashboard: python3 scripts/server_helper.py install --updates{self.same_flags()}"))
        return 0

    def set_image(self, image: str) -> None:
        """If this raises, the file is as it was. Going back puts the very file back, if nobody changed it since."""
        along = self.along.get(image, {})
        there = si.pairs(self.env_file.read_text(errors="surrogateescape"))
        ours = self.env | self.changed | {"SW_IMAGE": self.image_line}
        for key in ("SW_IMAGE", *along):
            if (now := there.get(key) or "") != (ours.get(key) or ""):
                shown = now.encode(errors="replace").decode()
                self.say(f"  ATTENTION: somebody wrote {key}={shown} into {self.env_file} while this ran. That is "
                         f"replaced: the server runs {image}.")
        was, made = self.wrote.get(self.env_file, (None, None))
        if was and image == self.named and all(self.env.get(k) == v for k, v in along.items()) and init_secrets.look(
                self.env_file) == made:
            init_secrets.replace(self.env_file, *was)
            del self.wrote[self.env_file]
            self.image_line = self.env.get("SW_IMAGE", "")
        else:
            self.writing(lambda: si.set_env_values(
                self.env_file, {"SW_IMAGE": None if image == si.IMAGE else image} | along))
            self.image_line = "" if image == si.IMAGE else image
        self.changed = along
        try:
            sync_dir(self.env_file.parent)
        except OSError as exc:
            self.say(f"    Written, but the disk did not confirm it: {self.reason_of(exc)} Look at SW_IMAGE in it if "
                     "this machine loses power soon.")

    def set_image_back(self, image: str, source: Path, as_before) -> None:
        """A settings file that cannot be written is no reason to leave the server stopped: it starts from the settings
        that were read before. But if `as_before` says that what ran before this command can simply run on, it does."""
        try:
            self.set_image(image)
        except (OSError, ValueError) as exc:
            if as_before():
                raise Stop(f"The image {image} could not be written to {self.env_file}: {self.reason_of(exc)} "
                           + self.way_out(source) + ", and run this again.") from exc
            self.say(f"    Failed: {self.reason_of(exc)} The server is started all the same.")
            self.trouble(f"The image {image} could not be written to {self.env_file}: {self.reason_of(exc)} The server "
                         "was started with the settings from before, but the next start goes by that file. "
                         + self.way_out(source, image))

    def switch(self, target: Path, manifest: dict, secrets: Path, old: str, new: str, active: dict[str, str]) -> int:
        def start():
            self.start_with(new)
            if not self.moved_on(active):
                raise Stop("podman-compose did not replace the containers")
        try:
            self.begun("switching", backup=str(target), own=True, newer=self.image_id(new))
            self.change("add the secret files and broker rules that the new version needs and that are missing (what "
                        "is there stays)", lambda: self.signals.whole(lambda: self.writing(
                            lambda: init_secrets.init(secrets, [], [], rotate=False))))
            self.change("write " + ", ".join(f"{k}={v}" for k, v in {"SW_IMAGE": new, **self.along.get(
                new, {})}.items()) + f" to {self.env_file}",
                        lambda: self.signals.whole(lambda: self.set_image(new)))
            self.change("start the new version (all containers of the project are made again)",
                        lambda: self.signals.whole(start))
            why = self.change(f"wait up to {self.wait_s:.0f} seconds for it to be healthy, and ask it for its version",
                              lambda: self.why_unhealthy(new))
            if why is None:
                self.signals.over = True  # the switch is done: there is nothing left to go back from
        except BaseException as exc:
            why = self.reason_of(exc).rstrip(".") if isinstance(exc, Exception) else "it was interrupted"
        if self.dry:
            self.say(f"  if it is not healthy: go back to {old}, with every event that was stored meanwhile")
            return 0
        if why is None:
            try:
                self.commit(f"The server runs {new} and is in order", f"go back to {old}")
            except NeedsPerson as exc:
                raise NeedsPerson(f"{exc}\nThe backup from just before: {target}") from None
            self.say_if_edited()
            self.say(f"\nUpgrade complete. The server runs {new} and reports version "
                     f"{self.image_version(new) or 'unknown'}.\n  The backup from just before: {target}\n"
                     f"  To go back: {self.rollback_line(target)}\n"
                     "  The old image is kept; remove it by hand when it is no longer needed.")
            return 0
        with self.signals.held():
            begun = self.moved_on(active)
        if not begun:
            self.say(f"\nThe new version was not started: {why}. The version that ran is started again.")
            with self.signals.held():
                self.start_again(active)
                self.put_back(target)
            self.image_line, self.changed = self.env.get("SW_IMAGE", ""), {}
            self.say_if_edited()
            if self.unwell:
                raise NeedsPerson(f"The upgrade was not done: {why}. The backup from just before: {target}")
            self.say(f"\nThe upgrade failed, and the server runs {old} again. The backup from just before: {target}")
            return 1
        self.say(f"\nThe new version is not in order: {why}. Going back to {old}.")
        with self.signals.held():
            self.put_back(target, settings=False)
            self.go_back(target, manifest, old, active)
        if self.unwell:
            raise NeedsPerson(f"The upgrade failed, and {old} runs again. The backup from just before: {target}")
        self.say(f"\nThe upgrade failed, and the server runs {old} again. " + (
            f"The logs of the new version are in {target}." if self.logs_kept else
            f"The backup from just before: {target}"))
        self.say_folder(old)
        return 1

    def say_folder(self, old: str) -> None:
        """After going back to an older broker: this folder can name a newer one, and the next start goes by that."""
        if not (broker := self.brokers.get(old)):
            return
        with contextlib.suppress(ValueError), self.signals.held():  # the way back is done, and that was said
            env = self.env | {"SW_IMAGE": old} | self.along[old]
            for fault in si.unusable(self.host, "podman", env, self.root):
                self.say(f"  Before the next start by signalweave_init.py: {fault}.")
            if not env.get(si.BROKER_KEY) and env.get(si.PULL_KEY) != "never" and (here := si.image_id(
                    self.host, "podman", si.broker_pin(self.root)[0])) != si.image_id(self.host, "podman", broker):
                commit = FROM_COMMIT.fullmatch(self.image_version(old) or "")
                self.say("  Before the next start by signalweave_init.py: the broker that runs again is not the one "
                         "that this folder names, and the settings name none, as before. A start would take the one of "
                         "this folder" + ", and download it" * (not here) + ". Put the folder back on the version "
                         "that runs" + (f" (git checkout {commit[2]})" if commit else "") + ", or repeat the "
                         "upgrade, without internet with --bundle.")

    def rollback_line(self, target: Path) -> str:
        return f"python3 scripts/server_upkeep.py rollback {quoted(target)}{self.same_flags()}"

    def newest_backup(self, parent: Path) -> tuple[Path, dict] | None:
        for made in sorted(parent.absolute().glob(f"{self.project}-*"), reverse=True):
            try:
                manifest = json.loads((made / MANIFEST).read_text())
                if manifest["project"] == self.project:
                    return made, manifest
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return None

    def way_to_start(self, env: dict[str, str], bundle: bool) -> str:
        """The command that starts the server without a download, if it is to be upgraded from a bundle or came from
        one. The folder can be on the newer version already, and name a broker that is not here."""
        line = self.start_line(self.profile())
        start = f"o start it, in the source tree: {line}"
        named, (pinned, _) = env.get(si.BROKER_KEY), self.pin()
        server = si.image_of(env)
        gone = [f"broker's image {named}"] * bool(named and BROKER_NAME.fullmatch(named) and not self.known_id(named))
        if env.get(si.PULL_KEY) == "never" and not self.known_id(server):
            gone.append(f"server's image {server}")
        if not gone and (named or not bundle or not pinned or line.startswith(si.BROKER_KEY)):
            return start
        version = self.image_version(server) or server.rpartition(":")[2]
        commit, fits = FROM_COMMIT.fullmatch(version), version == si.source_version(self.host, self.root)
        back = f"git checkout {commit[2]}" if commit else "put the folder on the version of this server"
        if gone:
            return (f"he {' and the '.join(gone)} cannot be started: not on this machine. The bundle that this server "
                    "came from brings back what is missing, in the source tree: " + f"{back}, then " * (not fits)
                    + self.init_line("--bundle", "DIR") + ". DIR is the folder of that bundle.")
        here, had = self.image_id(pinned), self.broker_before or self.running_broker()
        if here and here == (had or here) or fits:
            return start
        return (f"his folder is not on the version of this server, and names a broker that is not the one of before. "
                f"To start it without a download, in the source tree: {back}, then {line}, then git checkout - and "
                "repeat this.")

    def how_to_go_on(self, parent: Path, env: dict[str, str], bundle: bool) -> str:
        """The next command for a server that does not run as it should, from what is there: a run before this one can
        have ended halfway."""
        newest = self.newest_backup(parent)
        # an older backup than that of the version in the settings can have another broker
        fits = newest and newest[1].get("image_id") == self.image_id(si.image_of(env))
        had, runs = str(newest[1].get("broker") or "") if fits else "", self.running_broker()
        if had and not runs:
            self.broker_before = had
        # started after going back from a bundle's version with the broker of that, which no setting says
        other = had and not env.get(si.BROKER_KEY) and runs not in ("", had) and self.image_id(
            LOCAL_BROKER + had[:12]) == had
        start = self.way_to_start(env, bundle)
        images = {c["image_id"] for c in self.containers(*USING)} | {self.image_id(si.image_of(env))}
        if not newest:
            return "T" + start + (" --force-recreate" if len(images) > 1 and start.startswith("o ") else "")
        if images == {newest[1].get("image_id")} and not other:
            return "T" + start
        if other:
            return ("The broker is not the one that this server had. To go back to that: "
                    f"{self.rollback_line(newest[0])}\nIf the present one is meant: t{start}")
        return f"If an upgrade did not finish, go back first: {self.rollback_line(newest[0])}\nIf not: t{start}"

    def not_running(self) -> str:
        """What of this project has a container that does not run, or, for an edge, has none although there was one: a
        run that failed can have left it so. With the command to start it, because it can also be meant."""
        try:
            there = self.containers()
        except Stop:  # what was to be done is done
            return ""
        idle = [c for c in there if not c["running"]]
        ours = {c["service"] for c in idle} & {*USING, "mqtt", "edge"}
        if not any(c["service"] == "edge" for c in there) and (
                self.recorded == "full" or self.ask("volume", "inspect", f"{self.project}_edge-data") is not None):
            ours.add("edge")
        others = {c["service"] or c["id"]: c["id"] for c in idle if c["service"] not in ours}
        if not ours and not others:
            return ""
        full = "edge" in ours or any(c["service"] == "edge" for c in there)
        start = [f"{self.start_line('full' if full else 'server')}"] if ours else []
        start += [f"podman start {' '.join(others.values())}"] if others else []
        return (f"\nNot running now: {', '.join(sorted({*ours, *others}))}. If it should run, in the source tree: "
                + " && ".join(start))

    def same_flags(self) -> str:
        return (f" --project {self.project}" if self.project != si.PROJECT else "") + (
            f" --env-file {quoted(self.env_file)}" if self.env_file != self.root / "signalweave.env" else "")

    def save_logs(self, aside: Path, manifest: dict) -> None:
        """Logs that cannot be kept are no reason to leave a server on a version that does not work."""
        missing, why = set(USING), "podman did not give them."
        try:
            found = [c for c in self.containers(*USING) if c["image_id"] != manifest["image_id"]]
            missing = {c["service"] for c in found}
            if not found:
                self.say("    There are none: no container of that version is there.")
                return
            for c in found:
                path = aside / f"{c['service']}.log"
                if not path.exists():
                    text = self.ask("logs", "--tail", "500", c["id"])
                    if text is None:
                        continue
                    write_new(path, text.encode())
                missing.discard(c["service"])
        except (Stop, OSError) as exc:
            why = self.reason_of(exc)
        self.logs_kept = not missing
        if missing:
            self.say(f"    The logs of {', '.join(sorted(missing))} could not be kept: {why}")

    def new_aside(self, target: Path) -> Path:
        """A directory of this run's own for what it replaces: a run before it, in the same second, can have one."""
        for n in range(1, 1000):
            aside = target / (f"replaced-{self.stamp}" + (f"-{n}" if n > 1 else ""))
            try:
                if not self.dry:
                    aside.mkdir(mode=0o700)
                    sync_dir(target)
                return aside
            except FileExistsError:
                pass
        raise Stop(f"There are too many directories replaced-{self.stamp} in the backup.")

    def go_back(self, target: Path, manifest: dict, old: str, active: dict[str, str]) -> None:
        """Run `old` again without losing an event that the newer version confirmed: the node has erased its copy.

        If the old version's own check accepts the database as it is now, it stays. Only if that check refuses it (a
        newer schema, or damage) the snapshot takes its place, and every event that is only in the replaced database is
        added to it. `active`: the containers that ran before this command. If this fails, they are started again as
        long as they and the database files are those of before; else the message has the command to go on with."""
        aside, prepared, data = None, False, None
        try:
            if self.noted.get("stage") == "switching":  # of an upgrade: from now on it is not tried again
                with contextlib.suppress(Stop):
                    self.begun("switching", backup=str(target), back=True)
            aside = self.new_aside(target)
            self.change(f"keep the logs of the version that is left in {aside}",
                        lambda: self.save_logs(aside, manifest))
            self.change("stop core and the dashboard", self.stop)
            ready: dict[str, list[str]] = {}
            for name in (CORE, ACCOUNTS):
                refusal = self.change(
                    f"see if {old} can go on with the {'events' if name == CORE else 'accounts'} as they are now; if "
                    "it refuses them, the snapshot takes their place" + (", with the events stored since added to it"
                                                                      if name == CORE else ""),
                    lambda name=name: self.refusal(aside, manifest, old, name))
                if refusal:
                    self.say(f"    Not usable for {old}: {refusal}")
                    if not prepared:
                        prepared = True
                        self.step("Preparing the volume", self.box(old, "python", "-c", MAKE_WORK, WORK,
                                                                   mounts=[(self.volume, "/data", "rw")]))
                    ready[name] = self.prepare(target, aside, old, name)
            if ready:
                data = self.data_files(old)
                if data is None:
                    raise Stop("The database files could not be looked at.")
                self.note_lost(aside, sum(ready.values(), []))
                self.begun("switching", backup=str(target), back=True, replacing=True)
                self.change("put the snapshot in place", lambda: self.step("Putting it in place", self.box(
                    old, "python", "-c", PUT_IN_PLACE, WORK, *ready, mounts=[(self.volume, "/data", "rw")])))
            if not self.dry:
                self.say_steps_lost(old)
                self.say_limits_lost(old)
                self.say_given_lost(old)
            self.begun("switching", backup=str(target), back=True)
            self.change(f"write the image {old} to {self.env_file}", lambda: self.set_image_back(
                old, target, lambda: active and not self.moved_on(active) and (
                    data is None or self.data_files(old) == data)))
            self.change("start that version", lambda: self.start_with(old))
            broker = self.brokers.get(old)
            if not self.change("wait until it is healthy", lambda: self.wait_healthy(
                    USING + ("mqtt",) * bool(broker), self.wait_s), True):
                raise Stop(f"{old}{' or its broker' * bool(broker)} did not get healthy in {self.wait_s:.0f} seconds.")
            if not self.dry and (self.other_image(manifest["image_id"]) or self.other_broker(broker)):
                raise Stop(f"podman-compose did not replace the containers: they are not all of {old}. Look at podman "
                           "ps -a.")
            if not self.dry and (why := self.unseen(self.needed(), manifest["image_id"])):
                raise Stop(f"{old} runs, but {why}. Look at podman ps -a, then in the source tree: "
                           f"{self.start_line(self.profile())}")
            self.tell_lost(target)
        except Exception as exc:
            what = self.reason_of(exc)
            same_data = data is None or self.data_files(old) == data
            if same_data and prepared and self.box(old, "python", "-c", CLEAR, WORK,
                                                   mounts=[(self.volume, "/data", "rw")])[0]:
                self.say(f"  A copy of the data could not be removed from the volume {self.volume}: {WORK}. The next "
                         "rollback removes it.")
            if not same_data:
                self.tell_lost(target)
            elif aside:
                with contextlib.suppress(OSError):
                    (aside / LOST).unlink(missing_ok=True)  # nothing was replaced in this try
            if same_data and not self.moved_on(active):
                self.say(f"  Failed: {what}\n  The data and the containers are those of before" + (
                    ", so the version that ran is started again." if active else "."))
                self.start_again(active)
                self.put_back(target)
                if aside and not self.journal_kept:
                    shutil.rmtree(aside, ignore_errors=True)  # of this run, and nothing in it was replaced
                now = "" if self.unwell else ", and the server runs as before" if active else \
                    ", and the server is stopped as before"
                raise Stop(f"The rollback was not done{now}. The reason: {what}") from exc
            raise NeedsPerson(
                f"Going back did not finish: {what}\n" + ("The database was not changed. " if same_data else "")
                + f"When the cause is gone, go on with: {self.rollback_line(target)}\nLeave the nodes running: they "
                f"keep what core has not confirmed. The backup is in {target}. " + (
                    f"If the database had to be replaced, the replaced one is in {aside}; do not delete it. "
                    if aside else "") + "See \"Upgrade and roll back\" in "
                "docs/DEPLOYMENT.md.") from exc

    def say_steps_lost(self, old: str) -> None:
        """An older version signs people in with the password alone, and says nothing of it. No reason to stay on a
        version that does not work, so it is said and not more."""
        code, text = self.box(old, "python", "-c", STEPS_LOST, mounts=[(self.volume, "/data", "ro")])
        count = text.strip()
        if code or not count.isdigit():
            self.say(f"    Whether {old} knows the second step at sign-in could not be checked. If it does not, the "
                     "password alone is enough while it runs.")
        elif int(count):
            self.say(f"    THE SECOND STEP AT SIGN-IN IS OFF while {old} runs: it does not know it, so the password "
                     f"alone is enough. Accounts that have one: {count}. It is on again after the next upgrade.")

    def say_limits_lost(self, old: str) -> None:
        """An older version would show such an account everything, so its password is stored in a way that does not fit
        there."""
        code, text = self.box(old, "python", "-c", LIMITS_LOST, mounts=[(self.volume, "/data", "ro")])
        count = text.strip()
        if code or not count.isdigit():
            self.say(f"    Whether {old} knows accounts that see only some places could not be checked. If it does "
                     "not, those cannot sign in while it runs.")
        elif int(count):
            self.say(f"    Accounts that see only some places: {count}. THEY CANNOT SIGN IN while {old} runs: it does "
                     "not know limits. Do not give them a new password there: with it they would see everything. They "
                     "can sign in again after the next upgrade.")

    def say_given_lost(self, old: str) -> None:
        """An older version takes a password that an admin gave like any other, so the admin who gave it can go on
        using it."""
        code, text = self.box(old, "python", "-c", GIVEN_LOST, mounts=[(self.volume, "/data", "ro")])
        count = text.strip()
        if code or not count.isdigit():
            self.say(f"    Whether {old} knows that a password which an admin gave has to be replaced could not be "
                     "checked. If it does not, such a password signs in and stays.")
        elif int(count):
            self.say(f"    Accounts that still wait for a password of their own: {count}. While {old} runs, a password "
                     "that an admin gave signs in and is not asked to be replaced, so whoever gave it can use it. An "
                     "account that only-admin shut out stays shut.")

    def step(self, what: str, result: tuple[int, str]) -> str:
        if result[0]:
            raise Stop(f"{what} failed: {self.reason(result[1])}")
        return result[1]

    def refusal(self, aside: Path, manifest: dict, old: str, name: str) -> str | None:
        """Why the old version cannot use this database, or None if it can. Only an answer of its snapshot tool about
        the data counts. A check that could not be made says nothing about the data, which then has to stay as it is:
        the snapshot does not have the deletions, settings and account changes made since."""
        extra = ["--accounts"] if name == ACCOUNTS else []
        what = "accounts" if name == ACCOUNTS else "events"
        for _ in range(2):
            code, text = self.tool(old, "recover", f"/data/{name}", f"/backup/{aside.name}/check-{name}", *extra,
                                   mounts=[(self.volume, "/data", "ro"), (aside.parent, "/backup", "rw")])
            (aside / f"check-{name}").unlink(missing_ok=True)
            for left in aside.glob(".sw-copy-*"):  # of a check that was killed
                shutil.rmtree(left, ignore_errors=True)
            if code == 0:
                if name == CORE:
                    now = self.counts(name, code, text)["events"]
                    self.say(f"    Kept as it is: {now} events now, {manifest['events']} in the snapshot. Every event "
                             "stored since the snapshot is still there.")
                return None
            if re.search(r"^INCOMPLETE\b", text, re.M):
                # Usable, but the end of the journal is damaged, and SQLite drops that end at the next start.
                self.step("Keeping a copy of the database and its journal", self.raw_copy(aside, old, name))
                self.journal_kept = True
                self.say(f"    The {what} are kept as they are. {self.reason(text)} A copy with the journal is "
                         f"in {aside}.")
                return None
            # DatabaseError itself is SQLite's "malformed" or "not a database"; a full disk is an OperationalError
            if re.search(r"^(Refused: (?!linked path)|Snapshot failed \(DatabaseError\))", text, re.M):
                return self.reason(text)
            if text == NO_ANSWER:
                break
            self.host.sleep(5)
        raise Stop(f"The {what} could not be checked with {old}, so they were left as they are: {self.reason(text)}")

    def unused_since(self, target: Path, manifest: dict, newer: str) -> bool:
        """Rule 3: whether nothing was stored since the snapshot. Each event is a row, and so is each sign-in and each
        change that somebody makes, in the audit log, which is a chain: its end says all of it. `newer` reads the data,
        as the older version can refuse it. What is not known counts as used. Core and the dashboard do not run."""
        work = target / ".sw-copy-used"
        shutil.rmtree(work, ignore_errors=True)
        try:
            work.mkdir(mode=0o700)
            now = self.counts(CORE, *self.tool(newer, "recover", f"/data/{CORE}", f"/backup/{CORE}", mounts=[
                (self.volume, "/data", "ro"), (work, "/backup", "rw")]))
            return all(manifest.get(k) == v for k, v in now.items())
        except (Stop, OSError):
            return False
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def raw_copy(self, aside: Path, old: str, name: str) -> tuple[int, str]:
        return self.box(old, "python", "-c", RAW_COPY, name, f"/backup/{aside.name}",
                        mounts=[(self.volume, "/data", "ro"), (aside.parent, "/backup", "rw")])

    def prepare(self, target: Path, aside: Path, old: str, name: str) -> list[str]:
        """Make the snapshot ready in WORK, beside the live file, which is not changed. Returns what to say once it is
        in place."""
        mounts = [(self.volume, "/data", "rw"), (target, "/backup", "rw")]
        self.step("Keeping the replaced database", self.raw_copy(aside, old, name))
        self.step("Restoring the snapshot", self.tool(old, "restore", f"/backup/{name}", f"{WORK}/{name}", *(
            ["--accounts"] if name == ACCOUNTS else []), mounts=mounts))
        if name == ACCOUNTS:
            return ["The accounts are those of the snapshot. Changes to accounts since then have to be repeated."]
        kept = f"/backup/{aside.name}/{name}"
        code, text = self.tool(old, "carry", kept, f"{WORK}/{name}", mounts=mounts)
        carried = re.search(r"^(\d+) events carried over", text, re.M)
        if not carried:
            raise Stop(f"Adding the events stored since failed: {self.reason(text)}")
        longer = re.search(r"^Note: (Retention: [a-z0-9 ,]+)", text, re.M)  # the next start sweeps by it
        listed, changed = self.tool(old, "changes", f"/backup/{name}", kept, mounts=mounts[1:])
        if listed and not re.search(r"^INCOMPLETE\b", changed, re.M):  # with that word, the list is there too
            changed = (f"THE LIST COULD NOT BE MADE: {self.reason(changed)} Make it before you go on: see \"After a "
                       f"restore\" in docs/PI-OPERATIONS.md, with {target / name} and {aside / name}.")
        return [f"The snapshot is in place. {carried[1]} events that were stored after it were added.",
                *([f"{longer[1]}."] if longer else []),
                *([f"{self.reason(text)} The replaced database is kept in {aside}."] if code else []),
                "Not carried over: other settings, zones and choices made on the dashboard since the snapshot. "
                "Deletions, consent and retention changes since it (repeat them now):",
                *("  " + line for line in changed.splitlines())]

    def broker_of(self, source: Path, manifest: dict, now: str) -> tuple[str, dict[str, str | None]]:
        """An upgrade from a bundle changed the broker too. The broker's image that ran before it, whatever this folder
        names, and what the settings said of it. "" if the broker stays as it is: no bundle changed it, or the older
        one is not here any more. `now`: the one that the settings name."""
        said = si.by_compose((source / SETTINGS).read_text(errors="replace"))
        before = {k: said.get(k) or None for k in (si.BROKER_KEY, si.PULL_KEY)}
        ran = "" if before[si.BROKER_KEY] else manifest.get("broker", "")
        name = before[si.BROKER_KEY] or LOCAL_BROKER + ran[:12]
        if not BROKER_NAME.fullmatch(name):
            if BROKER_NAME.fullmatch(now):
                self.say(f"  ATTENTION: this backup does not say which broker ran. It stays the newer one, {now}.")
            return "", {}
        if not now:  # also after a way back that was cut off; only an upgrade from a bundle gives that name
            here = not before[si.BROKER_KEY] and self.known_id(name) == ran
            if not before[si.BROKER_KEY] and not self.known_id(name) and self.known_id(ran) and (
                    pinned := self.pin()[0]) and not self.known_id(pinned):
                here = self.keep_broker(name, ran)  # that of this folder would be downloaded, with the server stopped
            if not here and not before[si.BROKER_KEY]:
                self.other_than(name, ran)
        else:
            here = BROKER_NAME.fullmatch(now) and self.keep_broker(name, ran, now)
        self.broker_before = ran
        return (name, before) if here else ("", {})

    def other_than(self, name: str, ran: str) -> None:
        """Said if the recorded broker cannot be used; a server that never saw a bundle has it without our name."""
        taken = self.known_id(name)
        if self.pin()[1] == ran or not taken and self.known_id(ran):
            return
        self.say(f"  ATTENTION: the broker that ran before (image {ran[:12]}) " + (
            f"cannot be used, because its name belongs to another image. To take that away first: podman untag {name} "
            f"{name}" if taken else "is not on this machine any more")
            + ". This rollback starts the broker that this folder names.")

    def other_way(self, env: dict[str, str], ran: str) -> str:
        """To a broker for a rollback, without a download. The server can be down, so no upgrade."""
        ways = [f"bring the image {ran} from another computer (podman save there, podman load here)"] * bool(ran)
        version = self.image_version(si.image_of(env)) or ""
        if (commit := FROM_COMMIT.fullmatch(version)) and version != si.source_version(self.host, self.root):
            ways.insert(0, f"git checkout {commit[2]}, the version in the settings, if its broker is still here")
        return (", or ".join(ways) or "put the folder on a version whose broker is still here") + ". Then repeat this."

    def rollback(self, source: Path) -> int:
        env, secrets = self.an_install(source=source)
        with self.alone(secrets):
            source = source.absolute()
            manifest = self.read_backup(source)
            if manifest["project"] != self.project:
                raise Stop("This backup is of another project (--project). Nothing was changed.")
            self.recorded = manifest.get("profile")
            self.say(f"Rollback of the project {self.project}:")
            if self.recorded == "full" and (self.ours is None or "edge" in self.ours or "edge" in {
                    row[0] for row in self.before[0]}):
                self.kind = "full"
            elif self.recorded == "full":
                self.kind = "server"
                self.say("  The server of this backup had an edge, which was taken away since. It is not made again.")
            broker, before = self.broker_of(source, manifest, env.get(si.BROKER_KEY) or "")
            if broker:
                self.bundled = self.go_online() if before[si.PULL_KEY] == "never" else ""
                self.from_bundle |= bool(self.bundled)
            else:
                self.nothing_to_download(env, self.go_online())
            if set(self.well) == set(USING) and not self.absent(
                    self.left_running()) and not self.other_image(manifest["image_id"]) and self.image_id(
                    si.image_of(env)) == manifest["image_id"] and (
                    not broker or all(env.get(k) == v for k, v in before.items()) and not self.other_broker(broker)):
                # all of it, healthy, and the settings: a rollback that failed can leave less, and this one goes on
                self.tell_lost(source)  # one that was cut off at its very end did not come to that
                raise Stop("The server already runs the version of this backup. To put its data back, use `restore` "
                           "with a new project. Nothing was changed." + self.not_running())
            if not broker and not env.get(si.BROKER_KEY):
                self.have_broker(self.other_way(env, manifest.get("broker", "")))
            advice = "Copy the backup to another disk and give that path, or make room."
            if not os.access(source, os.W_OK | os.X_OK):
                raise Stop(f"{source} cannot be written to, and a rollback keeps what it replaces there. {advice} "
                           "Nothing was changed.")
            old = self.chosen(self.keep_image(manifest["image"], manifest["image_id"]))
            if broker:
                self.along[old], self.brokers[old] = before, broker
            self.need_space(source, self.room_for(self.probe(manifest["image_id"])), advice)
            self.begun("stopped")
            with self.signals.held():
                self.go_back(source, manifest, old, self.active())
                self.signals.over = True  # done and verified
        if self.unwell:
            raise NeedsPerson(f"The server runs {old} again.")
        if not self.dry and (hint := self.not_running()):
            self.say(hint)
        if not self.dry:
            self.commit(f"The server runs {old} again and is in order", "go back to it once more, or start nothing")
        self.say("Dry run: nothing was changed." if self.dry else f"\nRollback complete. The server runs {old}. The "
                 "source tree is still the newer one; upgrade only from a version that works.")
        if not self.dry:
            self.say_folder(old)
        return 0

    # -- restore ---------------------------------------------------------------------------------------
    def read_backup(self, source: Path) -> dict:
        """The manifest, after every file was compared with it."""
        if ":" in str(source):
            raise Stop("The path of the backup must not contain a colon. Nothing was changed.")
        try:
            manifest = json.loads((source / MANIFEST).read_text())
            files = manifest["files"]
            fine = manifest["format"] == FORMAT and {CORE, ACCOUNTS, SETTINGS} <= set(files) and all(
                isinstance(manifest[k], str) for k in ("image", "image_id", "project", "created")) and manifest.get(
                "profile", "server") in ("server", "full") and all(isinstance(
                manifest.get(k, ""), str) for k in ("version", "broker")) \
                and isinstance(manifest.get("schema", 0), int) and all(
                isinstance(p, str) for p in manifest.get("paths", {}).values()) and all(
                isinstance(f["mode"], int) and ".." not in Path(n).parts and not Path(n).is_absolute()
                for n, f in files.items())
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            fine = False
        if not fine:
            raise Stop(f"{source} is not a complete backup that this version can read. Nothing was changed.")
        for name, f in files.items():
            path = source / name
            if path.is_symlink() or not path.is_file() or sha256(path) != f["sha256"]:
                raise Stop("A file of this backup is missing or was changed. Nothing was changed on the server; use "
                           "another backup.")
        return manifest

    def restore(self, source: Path, secrets: Path, image: str | None, moved: dict[str, str], start: bool,
                online: bool = False, bundle: Path | None = None) -> int:
        self.need_podman()
        source, secrets = source.absolute(), secrets.absolute()
        manifest = self.read_backup(source)
        text = (source / SETTINGS).read_text()
        kept = si.pairs(text)
        self.refuse_postgres(kept)
        # as compose reads them: in quotes they are not plain, and passing over them would allow a download
        said = {k: "" if online or bundle else v for k, v in ({si.BROKER_KEY: "", si.PULL_KEY: ""}
                                                     | si.by_compose(text)).items()
                if k in (si.BROKER_KEY, si.PULL_KEY)}
        self.from_bundle = si.by_compose(text).get(si.PULL_KEY, "") in ("never", None)  # also with --online
        if odd := [k for k, v in said.items() if v is None]:
            raise Stop(f"The settings in this backup do not say plainly what {' and '.join(odd)} is, so it is not "
                       "known whether this server may download. With internet: repeat this with --online; without: "
                       "with --bundle and the folder of a bundle. Nothing was changed.")
        instead = "Nothing was changed. " + self.which_bundle(manifest) + "With internet: repeat this with --online."
        if said[si.PULL_KEY] == "never" or bundle:
            self.bundled = instead
        if self.containers() or self.ask("volume", "inspect", self.volume) is not None:
            raise Stop(f"The project {self.project} has containers or data already, and a restore never writes over "
                       "them. Give a new name with --project. Nothing was changed."
                       + self.begun_restore(manifest, secrets))
        for path, flag in ((self.env_file, "--env-file"), (secrets, "--secrets")):
            if os.path.lexists(path):
                raise Stop(f"{path} exists already, and a restore never writes over it. Give a new path with {flag}. "
                           "Nothing was changed." + (
                               f"\nIt is what a restore that did not finish left. To remove it: "
                               f"{self.remove_line([secrets])}" if (path / UNFINISHED).exists() else ""))
        if not si.fits(secrets):
            raise Stop(si.NO_PLACE)
        if bundle:
            cfg = self.look_into(bundle, secrets)
            if made_by := self.version_of(manifest):
                self.older_than_bundle(made_by, "The server that made this backup")
            else:
                self.say("  ATTENTION: this backup does not say from which commit its server was. Only the form of the "
                         "database is compared, so see for yourself that the bundle is not older than the backup.")
            if (own := si.by_compose(text).get(si.BROKER_KEY, "")) != "" and not BROKER_NAME.fullmatch(own or "-"):
                self.say("  ATTENTION: the settings in this backup name a broker of your own" + (
                    f", SW_BROKER_IMAGE={own}" if own else "") + ". The restored server gets that of the bundle.")
            said = {k: cfg.pins[k] for k in said}
        ours = moved | {"SW_SECRETS": str(secrets)}
        env, odd, notes = self.taken_over(text, {*ours, "SW_IMAGE", *said}, secrets, manifest)
        env = {k: v for k, v in env.items() if k not in said} | {k: v for k, v in said.items() if v} | ours
        if not bundle:
            self.nothing_to_download(env, instead)
        for bind, port, default in (("SW_MQTT_BIND", "SW_MQTT_PORT", 8883), ("SW_API_BIND", "SW_API_PORT", 8443)):
            if start and not self.host.port_free(env.get(bind, "127.0.0.1"), int(env.get(port, default))):
                raise Stop(f"{env.get(bind, '127.0.0.1')}:{env.get(port, default)} cannot be used: the port is taken "
                           "or the address is not this machine's. Use --bind, --mqtt-port and --api-port. Nothing was "
                           "changed.")
        self.say(f"Restore of {source} into the new project {self.project}:")
        for note in notes:
            self.say(f"  {note}")
        self.name_not_used(env)
        if bundle:
            image = self.load(cfg)
            self.knows_schema(image, manifest.get("schema", 0), "this backup", False)
            if not self.dry:
                self.broker_here(env, "Nothing was changed.")
        elif image:
            image = self.given_image(image)
        elif self.name_for(manifest["image"], manifest["image_id"]):
            image = manifest["image"]
        elif self.known_id(manifest["image_id"]) is not None:  # its name was given to another one since
            image = self.keep_image(manifest["image"], manifest["image_id"])
        else:
            self.say("  The image that made this backup is not on this machine.")
            image = self.build()
        env["SW_IMAGE"] = image = self.chosen(image)
        text = "# Written by scripts/server_upkeep.py restore. Holds no secret.\n" + "".join(
            f"{k}={v}\n" for k, v in env.items()) + "".join(f"{line}\n" for line in odd)
        for note in self.about_settings(text, env):
            self.say(f"  ATTENTION: {note}")
        has_tool = None if self.dry else self.has_tool(image)
        made: list = []
        try:
            self.change(f"put the secrets into {secrets}",
                        lambda: self.signals.whole(lambda: self.put_secrets(source, secrets, manifest, made)))

            def put_env():  # the last of it: a settings file says that the data is complete
                self.env_file.parent.mkdir(parents=True, exist_ok=True)
                write_new(self.env_file, text.encode())
                made.append(self.env_file)  # not before: another restore may have made that file meanwhile

            def make_volume():
                if self.ask("volume", "create", "--label", f"io.podman.compose.project={self.project}", "--label",
                            f"com.docker.compose.project={self.project}", "--label", f"{RESTORED}={self.mark}",
                            self.volume, timeout=300) is None and self.restored_by() != self.mark:
                    raise Stop("podman volume failed." if self.ask("volume", "inspect", self.volume) is None else
                               f"podman volume failed, but there is a volume {self.volume} now. It is not known who "
                               "made it, so it was left. If it is not in use: podman volume rm " + self.volume)
                made.append(self.volume)
            self.change(f"make the volume {self.volume}", lambda: self.signals.whole(make_volume))
            self.change("put the events and the accounts into it and compare them with the backup",
                        lambda: self.put_data(source, manifest, image, has_tool))
            with self.signals.held():  # from here on the restore stands, and a signal counts at the next step
                self.change(f"write the settings to {self.env_file}", put_env)
        except BaseException as exc:
            with self.signals.held():
                self.say_failed(exc)
                self.undo(made, self.reason_of(exc) if isinstance(exc, Exception) else "Interrupted.")
            raise
        env["_profile"] = manifest.get("profile", "server")
        try:
            self.change("take the mark of an unfinished restore away", (secrets / UNFINISHED).unlink)
            if not start:
                done = self.change("make the containers, not started (--no-start)",
                                   lambda: self.signals.whole(lambda: self.up(env, "--no-start")), True)
                if not done or not self.dry and (self.other_image(self.image_id(image)) or self.absent(
                        self.needed(env["_profile"]), running=False)):
                    raise Stop("The containers could not be made.")
            else:
                self.change("start the server", lambda: self.signals.whole(lambda: self.up(env)))
                if not self.change("wait until it is healthy", lambda: self.wait_healthy(USING, self.wait_s), True):
                    raise Stop(f"Core or the dashboard is not healthy after {self.wait_s:.0f} seconds. Look at: podman "
                               f"logs of the core and api containers of {self.project}.")
                if not self.dry and self.other_image(self.image_id(image)):
                    raise Stop(f"The containers do not run {image}.")
                if not self.dry and (missing := self.absent(self.needed(env["_profile"]))):
                    raise Stop(f"Core and the dashboard run, but {missing} does not.")
            self.signals.over = True  # done and verified
        except (Exception, KeyboardInterrupt, Interrupted) as exc:
            what = self.reason_of(exc) if isinstance(exc, Exception) else "Interrupted."
            compose = self.compose_line(env["_profile"])
            raise NeedsPerson(
                f"{what}\nThe data was restored completely and is still there: the volume {self.volume}, the secrets "
                f"in {secrets} (every key of the server) and the settings file {self.env_file}. The containers may be "
                f"there and running.\n  To start it, in the source tree: {self.start_line(env['_profile'])}\n"
                f"  To remove it: {compose} "
                f"down -v && {quoted('rm', '-r', secrets, self.env_file)}\nNo other project was touched.") from exc
        if self.dry:
            self.say("Dry run: nothing was changed.")
            return 0
        self.say(f"\nRestore complete: {manifest['events']} events and {manifest['accounts']} accounts as of "
                 f"{manifest['created']}, {'running' if start else 'not started,'} as {image}.\n"
                 "  Everyone signs in again with the password of that time. API tokens are not in it: make new ones.\n"
                 "  Nodes need no new enrolment if they reach the server under the same name or address and port.\n"
                 "  What was deleted, withdrawn or changed after the backup is NOT known here: repeat it now "
                 "(docs/PI-OPERATIONS.md, After a restore). Events confirmed after the backup are not in it.")
        return 0

    @staticmethod
    def version_of(manifest: dict) -> str:
        """What made the backup, or "". One from before that was noted has it in the name of the image, at most."""
        named = si.VERSION_TAG.fullmatch(manifest["image"])
        found = manifest.get("version") or (named[1] if named else "")
        return found if FROM_COMMIT.fullmatch(found) else ""

    def which_bundle(self, manifest: dict) -> str:
        found = FROM_COMMIT.fullmatch(self.version_of(manifest))
        return ("Without internet: repeat this with --bundle and the folder of a bundle"
                + (f" of version {found[1]} or a newer one" if found else "") + ". ")

    def taken_over(self, text: str, ours: set[str], secrets: Path, manifest: dict) -> \
            tuple[dict[str, str], list[str], list[str]]:
        """(settings, lines that are not plain, notes) for the new file, from the one in the backup. Lines without a =
        and comments stay behind; so does a line that is not plain if the restore sets that name (one of `ours`) or a
        plain line below it does. The others go to the end, those with an open quote last: there they can change
        nothing that is written here."""
        lines, odd = text.split("\n"), {o.line: o for o in si.odd_lines(text)}
        plain = {n: line for n, line in enumerate(lines, 1) if n not in odd}
        env, notes = self.moved_paths(si.pairs("\n".join(plain.values())), secrets, manifest)
        last = {line.partition("=")[0]: n for n, line in plain.items() if "=" in line}
        kept = []
        for n, o in sorted(odd.items(), key=lambda item: item[1].opens):
            if o.name not in ours and last.get(o.name, 0) < n:
                got, more = self.moved_paths(si.pairs(lines[n - 1]), secrets, manifest)
                notes += more
                for line in (f"{k}={v}" for k, v in got.items()):
                    if si.odd_lines(line):
                        kept.append(line)
                    else:  # the path in it was moved, and is written plainly now
                        env |= got
        return env, kept, notes

    def about_settings(self, text: str, env: dict[str, str]) -> list[str]:
        """What a person has to know of the settings file that a restore writes, and of the server that it starts."""
        notes, odd, by_hand = [], si.odd_lines(text), si.by_compose(text)
        if odd:
            notes.append(f"{self.env_file}, which this restore writes: {si.Unclear(odd)} This restore does not use "
                         "what is said there. Until it is corrected, init, its check, an upgrade and a rollback stop, "
                         "and a backup warns.")
        for name, what in (("SW_MQTT_BIND", "the broker"), ("SW_API_BIND", "the dashboard")):
            now, later = env.get(name) or si.LOOPBACK, by_hand.get(name, "")
            meant = f"If that is not meant, correct {name} in {self.env_file} and start the server again."
            if si.is_public(now):
                notes.append(f"{what} listens on {now}, which is not a private address: whoever can reach it can "
                             f"connect. {meant}")
            if later is None:
                notes.append(f"where {what} listens when somebody starts the server by hand with this file cannot be "
                             f"told: it can be open to everyone. Correct {name} in {self.env_file} before.")
            elif (later := later or si.LOOPBACK) != now and si.is_public(later):
                notes.append(f"{what} will listen on {later}, which is not a private address, when somebody starts the "
                             f"server by hand with this file. {meant}")
        return notes

    def moved_paths(self, kept: dict[str, str], secrets: Path, manifest: dict) -> tuple[dict[str, str], list[str]]:
        """The settings with every path that lay in the secrets directory of the source pointing into the new one, and
        what to say about the others. The backup says which these are, because the source can be another machine."""
        env, notes = dict(kept), []
        inside = manifest.get("paths", {})
        for key, text in paths_in(kept).items():
            below = inside.get(key)
            if below is None:
                notes.append(f"{key}={text} is kept as it is: the backup does not say that it is in the secrets "
                             "directory. See that it is right on this machine.")
                continue
            env[key] = os.path.normpath(secrets / below)
            if below != "." and not any(n == f"{SECRETS}/{below}" or n.startswith(f"{SECRETS}/{below}/")
                                        for n in manifest["files"]):
                notes.append(f"{key}={env[key]} is not in the backup: put that file there, or take the line out of the "
                             "new settings file.")
        return env, notes

    def remove_line(self, things: list) -> str:
        return " && ".join(f"podman volume rm {t}" if t == self.volume else quoted("rm", "-r", t)
                           for t in things) + ", then run this again."

    def begun_restore(self, manifest: dict, secrets: Path) -> str:
        """What to do if the project that is in the way is what an earlier try of this restore left."""
        if self.env_file.is_file():  # it is written last
            line = self.start_line(manifest.get("profile", "server"))
            return ("\nIf this is the restore that you began before, its data is complete. To start it, in the source "
                    f"tree: {line}")
        if self.containers() or not self.restored_by():  # never for a volume that can be a server's only one
            return ""
        left = [secrets] if (secrets / UNFINISHED).exists() else []
        return ("\nA restore made this volume, and there is no settings file here, which it writes last. If its last "
                f"lines said that this was left over: {self.remove_line([self.volume, *left])}")

    def restored_by(self) -> str:
        """The mark of the restore that made the volume, if one did."""
        return self.ask("volume", "inspect", "--format", f'{{{{index .Labels "{RESTORED}"}}}}', self.volume) or ""

    def has_tool(self, image: str) -> bool:
        code, _ = self.box(image, "test", "-f", OWN_TOOL, mounts=[], timeout=120)
        return code == 0

    def put_secrets(self, source: Path, secrets: Path, manifest: dict, made: list) -> None:
        secrets.parent.mkdir(parents=True, exist_ok=True)
        secrets.mkdir(mode=0o700)
        made.append(secrets)
        write_new(secrets / UNFINISHED, b"")
        for name, f in manifest["files"].items():
            if name.startswith(f"{SECRETS}/"):
                path = secrets / name.partition("/")[2]
                # as init_secrets makes them: containers read them as other user ids
                make_dirs(secrets, path.relative_to(secrets).parent, 0o755)
                write_new(path, (source / name).read_bytes(), f["mode"] & 0o755)

    def put_data(self, source: Path, manifest: dict, image: str, has_tool: bool | None) -> None:
        volume = (self.volume, "/data", "rw")
        for name, extra in ((CORE, []), (ACCOUNTS, ["--accounts"])):
            for what in (["python", "-c", MAKE_WORK, WORK], None, ["python", "-c", PUT_IN_PLACE, WORK, name]):
                if what:
                    code, text = self.box(image, *what, mounts=[volume])
                else:
                    code, text = self.tool(image, "restore", f"/backup/{name}", f"{WORK}/{name}", *extra,
                                           mounts=[volume, (source, "/backup", "ro")], has_tool=has_tool)
                if code:
                    raise Stop(f"The data could not be restored: {self.reason(text)}")
            if name == CORE:
                code, text = self.box(image, "python", "-c", PAUSE_ALERTS, mounts=[volume])
                if code:
                    raise Stop(f"Sending alerts could not be paused in the restored data: {self.reason(text)}")
                if text.strip() == "paused":
                    self.say("  Sending alerts is paused in this copy until an admin switches it on again.")
            code, text = self.tool(image, "verify", f"/data/{name}", *extra, has_tool=has_tool,
                                   mounts=[(self.volume, "/data", "ro")])
            if any(manifest[k] != v for k, v in self.counts(name, code, text).items()):
                raise Stop("The restored data is not what the backup says.")

    def undo(self, made: list, why: str) -> None:
        """Only what this very run made."""
        left: list = []
        for thing in reversed(made):
            if thing == self.volume:
                gone = self.ask("volume", "rm", self.volume) is not None
            else:
                try:
                    shutil.rmtree(thing) if thing.is_dir() else thing.unlink(missing_ok=True)
                except OSError:
                    pass
                gone = not os.path.lexists(thing)
            left += [] if gone else [thing]
        if left:
            raise NeedsPerson(f"{why}\nThe restore did not finish, and this part of it could not be removed again "
                              "(it can hold events and keys): " + ", ".join(map(str, left))
                              + ". No other project was touched.\n"
                              f"When the cause is gone: {self.remove_line(left)}")
        if made:
            self.say("  What this run had made (secrets, settings, volume) was removed again.")

    # -- the end of a command that was not done ----------------------------------------------------------
    def ended(self, exc: BaseException, restoring: bool) -> int:
        """The last lines and the exit status. That the server is as it was is said, or meant by status 1, only after
        looking. If more than one thing went wrong, all of them are said."""
        stopped = not isinstance(exc, Exception)
        text = "Interrupted." if stopped else str(exc) if isinstance(exc, Stop | NeedsPerson | si.Unclear) else \
            f"Failed: {self.reason_of(exc)}"
        if self.unwell:
            text += f"\n{self.unwell}"
        if self.unwell or isinstance(exc, NeedsPerson):
            self.say(f"\nTHE SERVER NEEDS ATTENTION. {text}")
            return 3
        if restoring:  # `undo` has looked
            left = ", except images that were built, loaded or named for it" * self.kept_image
            self.say(f"\n{text}" + f" Nothing of this restore is left{left}." * stopped)
            return 1
        same = self.as_it_was()
        if same is False or same is None and (stopped or self.touched):
            self.say(f"\nTHE SERVER NEEDS ATTENTION. {text} " + (
                "Podman did not say whether the server is as it was." if same is None else
                "The server is not as it was: other containers run than before, one is not healthy, or the settings "
                "file was changed.")
                + " Look at podman ps -a. To start it, in the source tree: "
                + self.start_line(self.kind or "<profile>") + (
                    "" if self.kind else " (<profile>: server, or full with an edge in the same stack)"))
            return 3
        self.say(f"\n{text}" + (" The server is as it was." if stopped else ""))
        return 1


# ---------------------------------------------------------------- command line

def parse(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="action", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", default=si.PROJECT, help="compose project name (default signalweave)")
    common.add_argument("--env-file", type=Path, default=ROOT / "signalweave.env",
                        help="the settings file that init wrote (default ./signalweave.env)")
    common.add_argument("--wait", type=float, default=180, metavar="SECONDS",
                        help="how long the server may take to get healthy (default 180)")
    common.add_argument("--dry-run", action="store_true", help="print the steps, change nothing")
    to = argparse.ArgumentParser(add_help=False)
    to.add_argument("--to", type=Path, default=ROOT / "backups", metavar="DIR",
                    help="where the new backup directory is made (default ./backups)")
    sub.add_parser("backup", parents=[common, to], help="make a verified backup; short stop of core and dashboard")
    up = sub.add_parser("upgrade", parents=[common, to], help="back up, build, switch, check, go back on failure")
    which = up.add_mutually_exclusive_group()
    which.add_argument("--image", help="use this image, which is already on this machine, and build nothing")
    which.add_argument("--bundle", type=Path, metavar="DIR", help="without internet: take the server and the broker "
                       "from this folder, which offline_bundle.py made, in the version of this source (experimental)")
    ready = sub.add_parser("prepare", parents=[common], help="build this version and leave the server as it is, so "
                                                              "that the dashboard can switch to it")
    ready.add_argument("--bundle", type=Path, metavar="DIR", help="without internet: load the server and the broker "
                       "from this folder, which offline_bundle.py made, in the version of this source (experimental)")
    back = sub.add_parser("rollback", parents=[common], help="run the version of an upgrade's backup again")
    back.add_argument("backup", type=Path)
    res = sub.add_parser("restore", parents=[common], help="put a backup into a new project")
    res.add_argument("backup", type=Path)
    res.add_argument("--secrets", type=Path, default=ROOT / "secrets", help="new secrets directory (default ./secrets)")
    which = res.add_mutually_exclusive_group()  # but --image with --online is fine
    which.add_argument("--bundle", type=Path, metavar="DIR", help="without internet: take the server and the broker "
                       "from this folder, which offline_bundle.py made, in the version of this source (experimental)")
    which.add_argument("--online", action="store_true",
                       help="the backup is of a server that was installed from a bundle: this one may download")
    res.add_argument("--image", help="use this image, which is already on this machine, and build nothing")
    res.add_argument("--bind", metavar="ADDRESS", help="this machine's address for the broker and the dashboard")
    res.add_argument("--api-port", type=int, help="default: as in the backup")
    res.add_argument("--mqtt-port", type=int, help="default: as in the backup")
    res.add_argument("--no-start", action="store_true", help="restore, but do not start the server")
    a = ap.parse_args(argv)
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,40}", a.project):
        ap.error("project name: lowercase letters, digits, - and _")
    if not 1 <= a.wait <= 3600:
        ap.error("--wait: 1 to 3600 seconds")
    if a.action == "restore":
        if a.image and a.bundle:
            ap.error("--image does not go with --bundle")
        for p in (a.api_port, a.mqtt_port):
            if p is not None and not 1 <= p <= 65535:
                ap.error("port out of range")
        if a.bind and not si.HOST_RE.match(a.bind):
            ap.error("--bind: an address of this machine")
    return a


def main(argv: list[str] | None = None, host: Host | None = None, out=None, kind=None) -> int:
    a = parse(argv)
    out = out or sys.stdout
    before = os.umask(0o077)
    work = (kind or Upkeep)(host or Host(), out, project=a.project, env_file=a.env_file, wait_s=a.wait, dry=a.dry_run)
    work.action = a.action
    handlers = {s: signal.signal(s, work.signals.note) for s in SIGNALS}
    try:
        with work.alone(work.env_file):  # before it is read; the secrets directory is known only then
            return work.over(act(work, a))
    except (Exception, KeyboardInterrupt, Interrupted) as exc:
        work.signals.over = True
        return work.over(work.ended(exc, a.action == "restore"))
    finally:
        os.umask(before)
        for s, h in handlers.items():
            signal.signal(s, h)


def act(work: Upkeep, a: argparse.Namespace) -> int:
    if a.action == "backup":
        return work.backup(a.to)
    if a.action == "upgrade":
        return work.upgrade(a.to, a.image, a.bundle)
    if a.action == "rollback":
        return work.rollback(a.backup)
    if a.action == "prepare":
        return work.make_ready(a.bundle)
    # the line that says that the address was chosen, or a certificate reissue would go by the default route
    moved = {"SW_API_BIND": a.bind, "SW_MQTT_BIND": a.bind, si.CHOSEN: a.bind, "SW_API_PORT": a.api_port,
             "SW_MQTT_PORT": a.mqtt_port}
    if os.path.realpath(a.secrets) == os.path.realpath(work.env_file):
        raise Stop("--secrets and --env-file are the same path. Give two. Nothing was changed.")
    with work.alone(a.secrets):
        return work.restore(a.backup, a.secrets, a.image, {k: str(v) for k, v in moved.items() if v is not None},
                            not a.no_start, a.online, a.bundle)


if __name__ == "__main__":
    sys.exit(main())
