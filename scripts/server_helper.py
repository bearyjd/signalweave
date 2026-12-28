#!/usr/bin/env python3
"""A small helper on the server (experimental, ADR-0043). It starts the server after a reboot, with nobody signed in.
If it is told to, it also carries out three things for an admin in the dashboard: a backup, the switch to a version that
was prepared here, and the way back from that.

    python3 scripts/server_helper.py install             # once, as the user who installed the server, without sudo
    python3 scripts/server_helper.py install --updates   # the same, and the dashboard can ask for those three things
    python3 scripts/server_helper.py status
    python3 scripts/server_helper.py remove              # nothing starts by itself any more

`install` writes one systemd user unit and starts it. It runs with the rights of this account and no others. It listens
nowhere, and no container gets anything from it. For a start without a sign-in the account needs "linger", which only an
administrator can switch on: `install` prints that command and does not run it.

After a reboot it starts the containers that ran before, as they are. It makes none, downloads nothing, and leaves out
what somebody had stopped. If the power went in the middle of `server_upkeep.py upgrade` or `rollback`, it ends that
first: it goes back to the version before, or finishes the upgrade if the new version had already stored something.

With --updates it looks into core's database every 15 seconds, with `podman exec`. Whoever controls that database can
ask too, so all that it takes from there is one of three words and a number, which it compares with its own notes. It
never takes a name, a path or a version from there, downloads nothing, deletes nothing, and does each thing only so
often.

Its notes and its log are in ~/.local/state/signalweave/<project>/.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import pwd
import re
import signal
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import server_upkeep as up  # noqa: E402  (same directory)
import signalweave_init as si  # noqa: E402

ROOT = si.ROOT
RUNNING, STAMP = up.RUNNING, up.STAMP
ASKED, LOG = "requests.json", up.LOG  # beside those of server_upkeep.py
EVERY_S = 15             # between two looks
STOPPED_S = 60           # so long it has to be stopped to count as stopped by somebody: a shutdown is over sooner
OFTEN_S, SELDOM_S = 600, 300  # a start that fails is tried again at each look for this long, then at this distance
GIVE_UP_S = 3600         # and then only once in this time
SAY_AGAIN_S = 6 * 3600   # what lasts is in the log again after this
ADDRESS_S = 1800         # so long the machine may take to get its address, before a way back is tried without it
TRIES = 3                # so often a way back may end with an error. One that was cut off too is none
AGAIN_S = 60             # between two of them
FIRST = ("mqtt", "core", "api", "edge")  # the order of the start
MARK = "# Written by scripts/server_helper.py. `install` replaces it, `remove` deletes it.\n"
NO_INSTALL = 78          # exit status: nothing to do until somebody runs `install`

# What the dashboard can ask for, and the answers: the same lists as in signalweave_core/serverhelper.py
ACTIONS = ("backup", "upgrade", "back")
COMMANDS = ("backup", "upgrade", "rollback")
RESULTS = ("done", "refused", "not_done", "went_back", "needs_person")
REASONS = ("limit", "full", "space", "target", "late", "changed", "other_version", "image_gone", "broker_gone",
           "stopped", "missing", "data", "unfinished", "failed", "unhealthy", "interrupted", "unwritten")
OPEN_S = 600             # a request that is older than this is not carried out any more
APART_S = {"backup": 12 * 3600, "change": 3600}  # between two of a kind; an upgrade and the way back are one kind
BACK_DAYS = 7            # so long the way back is offered. After that it is a decision for the terminal
MAX_BACKUPS = 8          # of the helper, that are still there. It deletes none, so somebody has to
FLOOR = 2 * 1024 ** 3    # what has to stay free on the disk beside a backup
TELL_S = 60              # the dashboard hears from the helper at least this often
REFUSALS = 20            # a day are logged and cost nothing else; each one after that begins the pause of its kind
VERSION = re.compile(r"[0-9A-Za-z._-]{1,64}")

# Run inside core's container. Fixed text; what it gets is JSON from here, by its standard input. It ends itself, also
# while SQLite works: ending `podman exec` from outside would leave it running.
TALK = """import json, signal, sqlite3, sys
signal.alarm(20)
said = sys.stdin.read()
db = sqlite3.connect("file:/data/core.db?mode=rw", uri=True, timeout=5)
db.text_factory = lambda raw: raw.decode(errors="replace")
if said:
    with db:
        db.execute("DELETE FROM settings WHERE key='server_helper'")
        if said != "null":
            db.execute("INSERT INTO settings VALUES ('server_helper', ?)", (said,))
row = db.execute("SELECT substr(value, 1, 2000) FROM settings WHERE key='server_request'").fetchone()
print(json.dumps({"request": row[0] if row and isinstance(row[0], str) else None}))"""
RECORD = """import json, signal, sys
from datetime import datetime, timezone
from signalweave_core.service import CoreService
signal.alarm(60)
core, said = CoreService("/data/core.db", backfill=False), json.loads(sys.stdin.read())
if not core.db.execute("SELECT 1 FROM audit WHERE kind='server.result' AND instr(detail, ?) > 0",
                       (said["request"],)).fetchone():
    core.audit(datetime.now(timezone.utc), "server.result", said)
core.close()
print("written")"""


class Host(up.Host):
    """What else is asked of the machine."""

    def linger(self) -> bool:
        """Whether the services of this account run without a sign-in."""
        return (Path("/var/lib/systemd/linger") / pwd.getpwuid(os.getuid()).pw_name).exists()

    def small(self, cmd: list[str], said: str, timeout: float = 90, most: int = 20_000) -> str | None:
        """What a command answers, or None if it fails, takes too long or answers more than `most` bytes: whoever
        controls a container could go on for ever."""
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
        except OSError:
            return None

        def end() -> None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)
        late = threading.Timer(timeout, end)
        late.daemon = True
        late.start()
        try:
            with contextlib.suppress(BrokenPipeError):
                p.stdin.write(said.encode())
                p.stdin.close()
            got = p.stdout.read(most + 1)
            if len(got) > most:
                end()
            return got.decode(errors="replace") if p.wait() == 0 and len(got) <= most else None
        finally:
            if p.returncode is None:
                end()
                p.wait()
            late.cancel()
            p.stdout.close()


class Log:
    """For the journal of systemd and for a file that stays readable without it."""

    def __init__(self, path: Path, now, out=None):
        self.path, self.now, self.out, self.failures = path, now, out, 0

    def write(self, text: str) -> None:
        lines = "".join(f"{self.now():%Y-%m-%dT%H:%M:%SZ} {line}\n" for line in text.splitlines() if line.strip())
        with contextlib.suppress(OSError, ValueError):
            if self.out:
                self.out.write(lines)
                self.out.flush()
        try:
            up.log_to(self.path, self.now(), text)
        except OSError:  # a full disk must not stop the server from starting
            self.failures += 1

    def flush(self) -> None:
        pass


def request_in(raw, now: datetime) -> dict | None:
    """One request, if it is in order and new enough. All of it is a stranger's: only these three fields are taken, and
    only in this form."""
    try:
        got = json.loads(raw)
        ident, action, target, asked = (got[k] for k in ("id", "action", "target", "asked"))
        fine = re.fullmatch("[0-9a-f]{32}", ident) and action in ACTIONS and re.fullmatch("[0-9a-f]{0,32}", target)
        age = now - datetime.strptime(asked, STAMP).replace(tzinfo=timezone.utc)
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        return None
    if not fine or not timedelta(minutes=-1) <= age < timedelta(seconds=OPEN_S):
        return None
    return {"id": ident, "action": action, "target": target}


class Mending(up.Upkeep):
    """The way back that this program begins by itself, because a command was cut off. It downloads nothing. `asked`:
    what was cut off is a way back that somebody asked for in the dashboard, and then its rules hold here too."""
    want, cause, went_back, made = {}, None, False, None
    # `own`: the backup was made by the very upgrade that was cut off, and nothing was stored since
    asked, own = "", False

    def refuse(self, cause: str, text: str):
        self.cause = cause
        raise up.Stop(text)

    def have_broker(self, otherwise):
        if (name := self.pin()[0]) and not self.known_id(name):
            self.refuse("broker_gone", f"The broker {name} is not here, and the helper downloads nothing.")

    def prepare(self, target, aside, old, name):
        """The snapshot would take the place of the data. That brings back what was deleted since and undoes withdrawn
        consent, and what else was done since. Only if nothing was (`own`) that needs no person (rule 3)."""
        if self.asked == "back" or not self.own:
            self.refuse("data", "The version before cannot use the data as it is now.")
        return super().prepare(target, aside, old, name)

    def have_prepared_broker(self, name, ident):
        if self.image_id(name) != ident:
            self.refuse("broker_gone", f"The broker {name} is not here, or is another one.")
        super().have_prepared_broker(name, ident)

    def protected(self, question: str, old: str) -> None:
        """Whoever has a stolen password could want to go back to a version that asks for no code."""
        code, text = self.box(old, "python", "-c", question, mounts=[(self.volume, "/data", "ro")])
        if code or text.strip() != "0":
            self.refuse("data", "The version before does not know how some accounts of this server are protected.")

    def say_steps_lost(self, old):
        self.protected(up.STEPS_LOST, old) if self.asked == "back" else super().say_steps_lost(old)

    def say_limits_lost(self, old):
        self.protected(up.LIMITS_LOST, old) if self.asked == "back" else super().say_limits_lost(old)

    def say_given_lost(self, old):
        self.protected(up.GIVEN_LOST, old) if self.asked == "back" else super().say_given_lost(old)


class Onward(Mending):
    """The end of an upgrade that was cut off after the new version had been in use: what is there now is of that
    version, so it is not taken away if it works."""

    def missing(self, exc):
        self.known = {c["service"] for c in exc.rows} - {None}

    def needed(self, profile=None):
        """Nothing runs after a power cut, so that does not say what somebody had stopped."""
        return self.ran() & {"mqtt", "edge"} | set(up.USING)

    def upgrade(self, parent, image, bundle=None):
        env, secrets = self.an_install()
        with self.alone(secrets):
            new, ran = si.image_of(env), self.ran() | set(up.USING)
            self.begun("switching", backup=self.left["backup"])
            if self.absent(ran, running=False) or self.other_image(self.image_id(new)):
                self.change(f"make the containers of {new} that are missing", lambda: self.start_with(new))
            else:
                self.ask("start", *(ident for service, ident, _, _ in self.before[0] if service in ran), timeout=300)
            if why := self.why_unhealthy(new):
                self.say(f"The new version is not in order: {why}.")
                return 1
            self.commit(f"The server runs {new} and is in order", "start it once more")
            self.say(f"Upgrade complete. The server runs {new}. To go back: "
                     f"{self.rollback_line(Path(self.left['backup']))}")
        return 0


class Careful(Mending):
    """A command of server_upkeep.py that nobody watches, and that an attacker may have asked for. Whatever would make a
    person at a terminal stop and think ends it. `want`: what has to be so, looked at under the command's own lock."""

    own = True  # an upgrade that fails goes back at once, with the backup that it just made

    @property
    def asked(self):
        return self.task

    def missing(self, exc):
        if self.task != "backup" or exc.services & set(up.USING):
            self.refuse("missing", str(exc))
        super().missing(exc)

    def an_install(self, backup=False, source=None):
        env, secrets = super().an_install(backup, source)
        rows = self.before[0]
        if self.task != "backup":
            if idle := sorted(service for service, _, _, runs in rows if not runs):  # compose would start it
                self.refuse("stopped", f"{', '.join(idle)} was stopped, and this would start it.")
            if up.along(self.root, env) != self.want["along"]:
                self.refuse("changed", "The folder or the settings were changed since this version was prepared.")
            if {image for service, _, image, _ in rows if service in up.USING} != {self.want["from"]}:
                self.refuse("other_version", "Another version runs than the one that this was prepared for.")
        if self.task != "back" and backups_of(self.want["to"], self.project) >= MAX_BACKUPS:
            self.refuse("full", f"There are {MAX_BACKUPS} backups that the helper made. Move or delete some.")
        return env, secrets

    def need_space(self, place, need, advice, so_far="Nothing was changed."):
        try:
            super().need_space(place, need + FLOOR, advice, so_far)
        except up.Stop:
            self.cause = "space"
            raise

    def given_image(self, name):
        if self.image_id(name) != self.want["image_id"]:
            self.refuse("image_gone", f"The image {name} is not here any more, or is another one.")
        return super().given_image(name)

    def build(self):
        self.refuse("image_gone", "The helper builds nothing.")

    def new_backup_dir(self, parent, need):
        self.made = super().new_backup_dir(parent, need)
        return self.made

    def go_back(self, *args):
        self.went_back = True
        super().go_back(*args)


def backups_of(parent: Path, project: str) -> int:
    """How many directories of the helper are there: those that a cut-off run left have data in them too."""
    found = [d for d in Path(parent).glob(f"{project}-*")
             if re.fullmatch(r"\d{8}T\d{6}Z", d.name[len(project) + 1:]) and d.is_dir()]
    return sum(not (d / up.MANIFEST).exists() or up.kept(d / up.MANIFEST).get("by") == "helper" for d in found)


def backup_of(parent: Path, project: str, doing: dict) -> str:
    """The backup that this upgrade made, if nothing is left that says which: the newest of the helper, of the version
    that ran before, that is not older than the request. "" if there is none."""
    for made in sorted(Path(parent).glob(f"{project}-*"), reverse=True):
        got = up.kept(made / up.MANIFEST)
        if got.get("by") == "helper" and got.get("project") == project and got.get("image_id") == doing["from"] and \
                str(got.get("created", "")) >= doing.get("began", ""):
            return str(made)
    return ""


def code_here() -> dict[str, str]:
    """The checksums of the scripts in this folder."""
    return {n: v for n, v in up.along(ROOT, {}).items() if n.endswith(".py")}


LOADED = code_here()  # of those that this program runs


def shown(version) -> str:
    """In the only form that the API passes on: it drops a report with another one as a whole."""
    return version if isinstance(version, str) and VERSION.fullmatch(version) else "unknown"


def names(got) -> set[str]:
    return {s for s in got if isinstance(s, str)} if isinstance(got, list) else set()


class Helper:
    def __init__(self, host: Host, project: str, out=None):
        self.host, self.project = host, project
        self.dir = up.state_dir(host, project)
        self.conf = up.kept(self.dir / up.HELPER)
        self.log = Log(self.dir / LOG, host.now, out)
        self.env_file = Path(self.conf.get("env_file", ""))
        self.stop = False
        self.heard = 0                           # the failures of the log when all that was lost had been told
        self.said: dict[str, float] = {}         # what need not be said at each look, and when it was
        self.quiet: dict[str, float] = {}        # service: since when it does not run
        self.began = self.next = host.monotonic()
        self.held = False                        # whether this program has the lock of the server now
        self.mending = False                     # whether `starting` is because a command had stopped the server
        self.unsaved: dict = {}                  # what the journal has to say and could not be written yet
        self.unsaved_over: dict = {}             # and what stands there instead
        self.open: dict = {}                     # the journal of a command that did not end, and nobody works on it
        self.blind = False                       # whether podman did not say at the last look what is there
        self.again = self.began                  # when the next start of something that is late may be tried
        self.empty: float | None = None          # since when podman knows no container at all
        self.updates = self.conf.get("updates") is True
        self.to = Path(self.conf.get("to", ROOT / "backups"))
        self.mem = up.kept(self.dir / ASKED)     # what was asked for and done
        self.dirty = False                       # whether that is not on the disk as it is here
        if not self.mem and os.path.lexists(self.dir / ASKED):  # not known is not "never": the limits begin now
            self.say(f"{self.dir / ASKED} cannot be read. The dashboard can ask again when the limits are over.")
            self.mem = {"began": {kind: host.now().strftime(STAMP) for kind in APART_S}}
        self.told: tuple = ()                    # when the dashboard heard from here, and what it could depend on
        self.look_again()

    def look_again(self) -> None:
        """For what is asked between the commands, which take a new one each."""
        self.eyes = up.Upkeep(self.host, self.log, project=self.project, env_file=self.env_file, root=ROOT)
        self.host.interrupted = lambda: False

    def say(self, text: str, once: bool = False) -> None:
        now = self.host.monotonic()
        if once and now - self.said.get(text, -SAY_AGAIN_S) < SAY_AGAIN_S:
            return
        self.log.write(text)
        if once:
            self.said[text] = now

    # -- what ran ---------------------------------------------------------------------------------------
    def begin(self) -> None:
        """At each start of this program. Another start of the machine: what ran before it is to be started."""
        got, boot = up.kept(self.dir / RUNNING), self.host.boot()
        self.wanted, self.seen = names(got.get("wanted")), names(got.get("seen"))
        self.starting = got.get("starting") is True
        if got.get("boot") != boot:
            self.seen, self.starting = set(), bool(self.wanted)
            self.say("The machine was started again. " + (
                f"What ran before: {', '.join(sorted(self.wanted))}." if self.wanted else "Nothing ran before." if got
                else f"{self.dir / RUNNING} cannot be read, so it is not known what ran before, and nothing is "
                "started. Start the server by hand; then it is known again."))
        self.written = None
        self.write()
        self.tell_left()

    def tell_left(self) -> None:
        """Rule 4, if the way back ended while the disk was full: nobody could read there what was lost."""
        before = self.log.failures
        if not up.unfinished(up.journal(self.dir)):
            for left in sorted({p.parents[1] for p in self.to.glob(f"{self.project}-*/replaced-*/{up.LOST}")}):
                self.eyes.tell_lost(left)
            self.eyes.lost_was_told()
            self.heard = before

    def write(self) -> None:
        now = {"boot": self.host.boot(), "wanted": sorted(self.wanted), "seen": sorted(self.seen),
               "starting": self.starting}
        if now != self.written:
            try:
                up.keep(self.dir / RUNNING, now)
                self.written = now
            except OSError as exc:
                self.say(f"{self.dir / RUNNING} could not be written ({exc.strerror}).", once=True)

    @contextlib.contextmanager
    def alone(self):
        """Yields whether nobody else works on this server. While this is held, nobody can begin. Whatever a decision
        goes by is read while it is held, and it is held until that is done and written down."""
        with contextlib.ExitStack() as held:
            try:
                held.enter_context(si.alone(self.env_file))
                self.held = True
            except (si.Busy, si.NoLock):
                pass
            try:
                yield self.held
            finally:
                self.held = False

    def look(self, known: set[str] = frozenset()) -> list[dict] | None:
        """The containers, or None if that is not known: podman does not say, or it says that there is none at all where
        some ran. That counts only when it has said so for ten minutes. Of a part of them each is known to be there;
        `start` waits for the others. `known`: what the answer has to have, or podman says of each one that is missing
        that it does not exist."""
        self.eyes.known = set(known)
        try:
            found = self.eyes.containers()
        except up.Stop as exc:
            if not isinstance(exc, up.Missing) or any(self.eyes.exists(s) for s in exc.services):
                self.say(f"{exc} It is asked again.", once=True)
                self.blind = True
                return None
            found = [c for c in exc.rows if not c["once"]]
        finally:
            self.eyes.known = set()
        if self.blind:  # the time for a start begins with the first answer
            self.blind, self.began, self.next = False, self.host.monotonic(), self.host.monotonic()
        if found or not self.wanted:
            self.empty = None
            return found
        now = self.host.monotonic()
        if self.empty is None:
            self.empty = now
            self.say("podman says that this server has no container at all. It is asked again.")
        return found if now - self.empty >= OFTEN_S else None

    def turn(self) -> None:
        """One look."""
        if self.heard != self.log.failures:
            self.tell_left()
        settled = self.is_settled()
        if not settled or self.starting:
            if self.starting or not self.open:  # with nobody at work, what somebody stops counts
                self.quiet.clear()
            with self.alone() as free:
                if free:
                    settled = self.settled()
                    note, before = up.journal(self.dir), self.open
                    self.open = note if up.unfinished(note) and self.left_to_a_person(note) else {}
                    if self.open and not before:
                        self.seen = set()  # what does not run now can be the work of that command
                    if (settled or self.open.get("serve")) and self.starting and (found := self.look()) is not None:
                        self.start(found)
            self.write()
        else:
            self.open = {}
        if (found := self.look()) is None:
            return
        late = {c["service"] for c in found if not c["running"]} & (self.wanted - self.seen)
        if (settled or self.open.get("serve")) and late and not self.starting and self.host.monotonic() >= self.again:
            self.starting, self.began, self.next = True, self.host.monotonic(), self.host.monotonic()
        elif (settled or self.open) and not self.starting:
            self.watch(found)
        self.write()
        if self.updates and not self.stop:
            self.serve(found, settled)

    def left_to_a_person(self, note: dict) -> bool:
        return note["stage"] == "person" or not note.get("by") and note.get("boot") == self.host.boot()

    def watch(self, found: list[dict]) -> None:
        """Keep in mind what runs, and what somebody stopped. A command of server_upkeep.py stops things too, and so
        does a shutdown: neither counts. Nor does a container that is not there."""
        running, now = {c["service"] for c in found if c["running"]} - {None}, self.host.monotonic()
        self.wanted |= running
        self.seen |= running
        gone = self.wanted & self.seen & {c["service"] for c in found if not c["running"]}
        self.quiet = {s: self.quiet.get(s, now) for s in gone}
        if not any(now - since >= STOPPED_S for since in self.quiet.values()):
            return
        with self.alone() as free:
            note = up.journal(self.dir)
            if not free or not self.is_settled() and not self.left_to_a_person(note):
                self.quiet.clear()
                return
            idle = {c["service"] for c in self.look() or [] if not c["running"]}
            for s in sorted(s for s, since in self.quiet.items() if now - since >= STOPPED_S and s in idle):
                if up.unfinished(note) and s in names(note.get("ran")):  # what ends that does not start it either
                    note = note | {"ran": sorted(names(note["ran"]) - {s})}
                    if not self.close(note):
                        continue
                self.wanted.discard(s)
                self.say(f"{s} was stopped, so it will not be started after a reboot, until it has run again.")

    # -- the start after a reboot -----------------------------------------------------------------------
    def start(self, found: list[dict]) -> None:
        """The containers that ran before, as they are: compose would make new ones if the folder has changed, and could
        want an image that is not here. Under the lock. `starting` ends when they were seen running."""
        now = self.host.monotonic()
        self.seen |= {c["service"] for c in found if c["running"]} & self.wanted
        idle = [c for c in found if c["service"] in self.wanted - self.seen and not c["running"]]
        missing = self.wanted - {c["service"] for c in found}
        needs = {c["id"]: self.needs_stopped(c, found) for c in idle}
        left = [c for c in idle if needs[c["id"]] is not True]
        if not left and (not missing or now - self.began >= OFTEN_S):
            if missing:
                self.say(f"Without a container, so not started: {', '.join(sorted(missing))}.")
            self.starting, self.again = False, now + OFTEN_S
            self.say(f"Running: {', '.join(sorted(self.seen)) or 'nothing'}.")
            return
        if now - self.began > GIVE_UP_S:
            self.starting, self.again = False, now + GIVE_UP_S
            self.say(f"Not started: {', '.join(sorted(c['service'] for c in left))}. Look at podman ps -a. It is tried "
                     "again every hour.", once=True)
            return
        left = [c for c in left if needs[c["id"]] is False]
        if not left or now < self.next:
            return
        left.sort(key=lambda c: (FIRST.index(c["service"]) if c["service"] in FIRST else len(FIRST), c["service"]))
        fine = self.eyes.ask("start", *(c["id"] for c in left), timeout=300) is not None
        what = ", ".join(c["service"] for c in left)
        self.say(f"Started: {what}." if fine else f"Could not be started yet: {what}. It is tried again.", once=True)
        now = self.host.monotonic()
        self.next = now if now - self.began < OFTEN_S else now + SELDOM_S

    def needs_stopped(self, container: dict, found: list[dict]) -> bool | None:
        """Whether podman would start something with it that somebody had stopped: it starts what a container needs.
        None: podman does not say what this one needs, so it waits."""
        stopped = {c["id"]: c["service"] for c in found if not c["running"] and c["service"] not in self.wanted}
        look, known = [container["id"]] if stopped else [], set()
        while look:
            ident = look.pop()
            if ident in known:
                continue
            known.add(ident)
            if ident in stopped:
                self.say(f"{container['service']} is not started: it needs {stopped[ident]}, which was stopped.",
                         once=True)
                return True
            try:
                needs = json.loads(self.eyes.ask("inspect", "--format", "{{json .Dependencies}}", ident) or "")
            except ValueError:
                needs = ""
            if needs is not None and not isinstance(needs, list):
                self.say(f"podman does not say what {container['service']} needs, so it is not started yet.", once=True)
                return None
            look += [i for i in needs or [] if isinstance(i, str)]
        return False

    # -- a command that did not end ---------------------------------------------------------------------
    def is_settled(self) -> bool:
        return not self.unsaved and not up.unfinished(up.journal(self.dir))

    def settled(self) -> bool:
        """Whether no command of server_upkeep.py was cut off, or that is mended now. Under the lock."""
        if self.unsaved and up.kept(self.dir / up.JOURNAL) != self.unsaved_over:
            self.unsaved = {}  # another command has written there since
        if self.unsaved and not self.close(self.unsaved):
            return False
        self.unsaved = {}
        note = up.journal(self.dir)
        if not up.unfinished(note):
            self.mending = False
            return True
        if note["stage"] == "person":
            if note.get("ran") and note.get("decided", note.get("boot")) != self.host.boot():
                self.as_it_is(note)
            else:
                self.for_a_person(note)
            return False
        if not note.get("by") and note.get("boot") == self.host.boot():  # they are there
            self.say(f"The {note.get('action', 'command')} that somebody began at the terminal was cut off. "
                     + self.ways_on(note), once=True)
            return False
        return self.start_as_before(note) if note["stage"] == "stopped" else self.go_back(note)

    def ways_on(self, note: dict) -> str:
        """The commands that end what was not finished."""
        backup = note.get("backup")
        return (f"In {ROOT}: " + (f"to go back, {self.eyes.rollback_line(Path(backup))}\n" if isinstance(backup, str)
                                  else "look at podman ps -a.\n")
                + "If the server is in order as it runs, or when it is again: python3 scripts/server_helper.py install"
                + self.eyes.same_flags())

    def start_as_before(self, note: dict) -> bool:
        """Nothing else was done than to stop the server, so the containers are those of before. The journal says so
        until they were seen running."""
        self.wanted |= names(note.get("ran"))
        if not self.mending:
            self.say("A command had stopped the server and was cut off. The server is started as it was.")
            self.mending = self.starting = True
            self.seen, self.began, self.next = set(), self.host.monotonic(), self.host.monotonic()
        if self.starting and (found := self.look()) is not None:
            self.start(found)
        if self.starting:
            return False
        if why := self.eyes.unseen(names(note.get("ran")), None, names(note.get("sick"))):  # rule 1
            if self.host.monotonic() - self.began >= OFTEN_S:
                self.leave(note, f"It was started, but {why}.")
            return False
        if not self.close(note | {"stage": "ended"}):
            return False
        self.mending = False
        return True

    def close(self, note: dict) -> bool:
        """Whether the journal says this now, on the disk."""
        if self.eyes.save(note):
            return True
        self.say(f"{self.dir / up.JOURNAL} could not be written. It is tried again.", once=True)
        return False

    def for_a_person(self, note: dict) -> None:
        what = {"upgrade": "An upgrade", "rollback": "A way back", "backup": "A backup"}.get(
            note.get("action"), "An upgrade or a way back")
        self.say(f"{what} did not end. " + ("The server is started as it is" if note.get("serve") else
                                            "This server is not started or changed by itself")
                 + ", and a person has to end it. " + self.ways_on(note), once=True)

    def leave(self, note: dict, why: str) -> None:
        """To a person."""
        self.say(why)
        if self.close(note | {"stage": "person", "decided": None}):
            self.mending = False
            self.as_it_is(note | {"stage": "person"})

    def as_it_is(self, note: dict) -> None:
        """What is there is started if it is one version, with nothing missing: that server is better than none. Decided
        at each start of the machine, and not before podman says all of it."""
        ran = names(note.get("ran"))
        if (rows := self.look(ran | set(up.USING))) is None:
            return
        found = {c["service"]: c["image_id"] for c in rows}
        serve = ran | set(up.USING) <= set(found) and len({found[s] for s in {*up.USING, "edge"} & set(found)}) == 1
        note = note | {"serve": serve, "decided": self.host.boot()}
        if self.close(note):
            if serve:
                self.wanted |= ran
                self.start_again()
            self.for_a_person(note)

    def start_again(self) -> None:
        """What ran before and does not run now."""
        self.starting, self.seen = True, set()
        self.began = self.next = self.host.monotonic()

    def unused(self, note: dict) -> bool:
        """Rule 3, for what was cut off. Stops core and the dashboard: a copy of data that change says nothing."""
        backup, newer = Path(note["backup"]), note.get("newer")
        manifest = up.kept(backup / up.MANIFEST)
        if not isinstance(newer, str) or not manifest:
            return False
        try:
            self.eyes.stop()
            return self.eyes.unused_since(backup, manifest, newer)
        except up.Stop as exc:
            self.say(str(exc), once=True)
            return False

    def go_back(self, note: dict) -> bool:
        """The upgrade, or the way back, was cut off after the first change. An upgrade goes on if the new version was
        in use and works; else a rollback makes one version of it."""
        now = self.host.monotonic()
        if now < self.next:
            return False
        try:
            env = self.eyes.settings()
        except up.Stop as exc:
            self.say(str(exc), once=True)
            return False
        ran, backup = names(note.get("ran")), note.get("backup")
        if (found := self.look(ran)) is None:
            return False
        self.wanted |= ran
        if up.along(ROOT, env, up.WRITTEN) != note.get("along"):
            self.leave(note, "The folder or the settings were changed since, so the way back is not begun by itself.")
            return False
        if note.get("tries", 0) >= TRIES or not isinstance(backup, str):
            self.leave(note, "The way back was tried and did not end.")
            return False
        if away := [a for a in si.binds_of(env) if a not in (si.LOOPBACK, "0.0.0.0", "localhost")
                    and not self.host.own_address(a)]:
            self.say(f"Waiting for this machine to have the address {away[0]}.", once=True)
            if now - self.began < ADDRESS_S:
                return False
        stopped = {c["service"] for c in found if not c["running"]} - {None} - self.wanted
        about, unused = {"by": note.get("by") or "start", "asked": note.get("asked", "")}, self.unused(note)
        if not unused and note.get("action") == "upgrade" and not note.get("back") and note.get(
                "newer") == self.eyes.image_id(si.image_of(env)):
            self.say("An upgrade was cut off after the new version had been in use. It is started again.")
            work = self.upkeep("upgrade", kind=Onward, task=note.get("asked", ""), **about)
            if self.is_settled():
                return self.mended("The new version runs, and its data was not touched.", stopped)
            if self.stop or work.finished:  # it works, and only that could not be written yet
                return False
        self.say("An upgrade or a way back was cut off. Going back to the version before it.")
        work = self.upkeep("rollback", backup, kind=Mending, task=note.get("asked", ""),
                           own=note.get("own") is True and unused, **about)
        ident = up.kept(Path(backup) / up.MANIFEST).get("image_id")
        if work.status == 1 and ident and not work.cause and not self.eyes.unseen(
                ran | set(up.USING), ident, names(note.get("sick"))):
            # it had ended, only the journal did not say so
            if self.close(note | {"stage": "ended", "status": 0, "action": "rollback"}):
                work.lost_was_told()
        if self.is_settled():
            return self.mended("The version before the upgrade runs again.", stopped)
        self.next, note = self.host.monotonic() + AGAIN_S, up.journal(self.dir)
        if note.get("stage") == "switching" and not self.stop:
            if work.cause:
                self.leave(note, "The way back needs a person: it would put the data of the backup in the place of "
                                 "what is there." if work.cause == "data" else "The way back needs a person.")
            else:
                self.close(note | {"tries": note.get("tries", 0) + 1})
        return False

    def mended(self, text: str, stopped: set[str]) -> bool:
        """Compose starts all that it knows, also what somebody had stopped, and leaves alone what it does not know."""
        self.say(text)
        if again := [c for c in self.look() or [] if c["service"] in stopped and c["running"]]:
            self.eyes.ask("stop", "-t", "60", *(c["id"] for c in again), timeout=240)
            self.say(f"Stopped again, as it was before: {', '.join(sorted(c['service'] for c in again))}.")
        self.start_again()
        return True

    def upkeep(self, action: str, *more: str, by: str, kind, **about) -> up.Upkeep:
        """Run a command of server_upkeep.py under the lock that is held here, with its own checks and way back. A
        signal ends that one first."""
        made: list = []

        def make(*a, **k):
            made.append(kind(*a, **k))
            for name, value in (about | {"by": by, "held": self.held}).items():
                setattr(made[0], name, value)
            return made[0]
        status = up.main([action, *more, "--project", self.project, "--env-file", str(self.env_file)], self.host,
                         self.log, make)
        made[0].status = status
        self.stop |= made[0].signals.came
        self.unsaved, self.unsaved_over = made[0].unsaved, up.kept(self.dir / up.JOURNAL)
        self.look_again()
        return made[0]

    # -- what the dashboard asks for ----------------------------------------------------------------------
    def serve(self, found: list[dict], settled: bool) -> None:
        core = next((c["id"] for c in found if c["service"] == "core" and c["running"]), None)
        if not core:
            return
        if self.dirty:
            self.save()
        if self.mem.get("doing"):
            with self.alone() as free:
                if not free or not self.resumed():
                    return
        note, now = "", self.host.monotonic()
        depends = (settled, self.open, self.mem.get("last"), self.when_prepared())
        if not self.told or now - self.told[0] >= TELL_S or self.told[1] != depends:
            if self.newer_code():
                self.say("The scripts in this folder are those of the prepared version. The helper starts anew with "
                         "them.")
                self.stop = True
                return
            note = json.dumps(self.report(found))
        try:
            got = json.loads(self.talk(core, TALK, note) or "null")
            raw = got["request"]
        except (ValueError, KeyError, TypeError, RecursionError):
            return
        if note:
            self.told = (now, depends)
        self.record(core)
        if isinstance(raw, str) and (asked := request_in(raw, self.host.now())):
            self.answer(asked, core)

    def talk(self, core: str, script: str, said: str) -> str | None:
        return self.host.small(["podman", "exec", "-i", core, "python", "-c", script], said)

    def when_prepared(self) -> int:
        try:
            return (self.dir / up.PREPARED).stat().st_mtime_ns
        except OSError:
            return 0

    def newer_code(self) -> bool:
        """Whether this folder has other scripts than this program runs, and somebody has prepared a version with
        them. Without that a `git pull` may be going on."""
        here, ready = code_here(), up.kept(self.dir / up.PREPARED).get("along")
        return here != LOADED and isinstance(ready, dict) and all(ready.get(n) == v for n, v in here.items())

    def save(self) -> bool:
        try:
            up.keep(self.dir / ASKED, self.mem)
            self.dirty = False
            return True
        except OSError as exc:
            self.dirty = True
            self.say(f"{self.dir / ASKED} could not be written ({exc.strerror}), so nothing is done for the dashboard.",
                     once=True)
            return False

    def free_from(self, kind: str) -> datetime | None:
        """When the next of this kind may begin; None: now. A time ahead of the clock was written by a clock that was
        wrong, and counts from now on."""
        now = self.host.now()
        try:
            last = datetime.strptime(self.mem.get("began", {})[kind], STAMP).replace(tzinfo=timezone.utc)
        except (ValueError, KeyError, TypeError):
            return None
        if last > now:
            self.mem["began"][kind], last = now.strftime(STAMP), now
        free = last + timedelta(seconds=APART_S[kind])
        return free if free > now else None

    def offered(self, found: list[dict]) -> dict | None:
        """The prepared version, with what speaks against it now, if anything."""
        ready = up.kept(self.dir / up.PREPARED)
        runs = {c["image_id"] for c in found if c["service"] in up.USING}
        if ready.get("root") != str(ROOT) or runs == {ready.get("image_id")}:
            return None
        why = "changed" if self.along_now() != ready.get("along") else \
            "other_version" if runs != {ready.get("from")} else \
            "image_gone" if self.eyes.image_id(str(ready.get("image"))) != ready.get("image_id") else \
            "broker_gone" if ready.get("broker") and self.eyes.image_id(str(ready["broker"])) != ready.get(
                "broker_id") else \
            self.idle(found) or ("full" if backups_of(self.to, self.project) >= MAX_BACKUPS else None)
        return ready | {"version": shown(ready.get("version")), "why": why}

    def along_now(self) -> dict[str, str]:
        try:
            return up.along(ROOT, si.pairs(self.env_file.read_text()))
        except (OSError, ValueError):
            return {}

    def idle(self, found: list[dict]) -> str | None:
        """Whether something was stopped, which an upgrade and the way back would start, or taken away, which they would
        make again: then `install` says that this is meant."""
        return "stopped" if any(c["service"] and not c["running"] for c in found) else "missing" if self.wanted - {
            c["service"] for c in found} else None

    def way_back(self, found: list[dict]) -> dict | None:
        """The last upgrade made through the dashboard, while its version runs and not too much time has passed, with
        what speaks against undoing it there, if anything."""
        last = self.mem.get("upgrade")
        if not isinstance(last, dict) or {c["image_id"] for c in found if c["service"] in up.USING} != {
                last["image_id"]} or not (Path(last["backup"]) / up.MANIFEST).is_file():
            return None
        until = datetime.strptime(last["at"], STAMP).replace(tzinfo=timezone.utc) + timedelta(days=BACK_DAYS)
        if self.host.now() >= until:
            return None
        why = "changed" if self.along_now() != last["along"] else \
            "image_gone" if self.eyes.image_id(last["from"]) != last["from"] else \
            self.idle(found)
        return last | {"until": until.strftime(STAMP), "why": why}

    def report(self, found: list[dict]) -> dict:
        """What the dashboard shows. No path, no name of a file, and nothing that was read from the database."""
        ready, back, doing = self.offered(found), self.way_back(found), self.mem.get("doing")
        free = {k: self.free_from(k) for k in APART_S}
        return {"v": 1, "at": self.host.now().strftime(STAMP), "project": self.project,
                "person": bool(self.unsaved or self.open) or up.journal(self.dir).get("stage") == "person",
                "open": self.open.get("action") if self.open.get("action") in COMMANDS else None,
                "doing": {k: doing[k] for k in ("id", "action")} if doing else None,
                "offer": {"id": ready["offer"], "version": ready["version"], "why": ready["why"]} if ready else None,
                "back": {k: back[k] for k in ("id", "version", "until", "why")} if back else None,
                "free_from": {k: v.strftime(STAMP) if v else None for k, v in free.items()},
                "backups": backups_of(self.to, self.project), "most": MAX_BACKUPS, "last": self.mem.get("last")}

    def answer(self, asked: dict, core: str) -> None:
        if asked["id"] not in self.mem.get("handled", []):
            with self.alone() as free:  # if somebody works at the terminal it waits, until it is too old
                if free:
                    self.do(asked, core)

    def refused_today(self) -> list:
        today, said = f"{self.host.now():%Y-%m-%d}", self.mem.get("refusals")
        return said if said and said[0] == today else [today, 0]

    def do(self, asked: dict, core: str) -> None:
        """Decide and carry out, under the lock. What a look at the own notes refuses comes first: podman is not asked
        for that."""
        done, action = self.mem.get("handled", []), asked["action"]
        kind, spent = "backup" if action == "backup" else "change", self.refused_today()[1] >= REFUSALS
        there = up.kept(self.dir / up.PREPARED).get("offer") if action == "upgrade" else (
            self.mem.get("upgrade") or {}).get("id")
        why = "unfinished" if not self.is_settled() else "limit" if self.free_from(kind) else \
            "target" if action != "backup" and asked["target"] != there else None
        before = dict(self.mem.get("began", {}))
        if not why:
            if (found := self.look()) is None:
                return
            ready, back = self.offered(found), self.way_back(found)
            if action == "backup":
                why = "full" if backups_of(self.to, self.project) >= MAX_BACKUPS else None
            else:
                chosen = ready if action == "upgrade" else back
                why = chosen["why"] if chosen else "target"
            if why and spent:
                self.mem["began"] = before | {kind: self.host.now().strftime(STAMP)}
        doing = {"id": asked["id"], "action": action, "target": asked["target"],
                 "began": f"{self.host.now():%Y%m%dT%H%M%SZ}"}
        self.mem["handled"] = [*done, asked["id"]][-200:]  # a request is too old long before it falls out of this
        if why:
            self.finish(doing, "refused", why)
            return
        if action == "upgrade":
            doing |= {k: ready[k] for k in ("image", "image_id", "from", "along")}
            doing["after"] = ready.get("after") or ready["along"]  # a bundle's switch also changes the settings
        elif action == "back":
            doing |= {"backup": back["backup"], "from": back["image_id"], "image_id": back["from"],
                      "along": back["along"]}
        self.mem["began"] = before | {kind: self.host.now().strftime(STAMP)}
        self.mem["doing"] = doing
        if not self.save():  # or it could be done again and again
            self.mem.pop("doing")
            self.mem["began"], self.mem["handled"] = before, done
            return
        self.say(f"Asked for in the dashboard: {action} ({asked['id']}).")
        self.talk(core, TALK, json.dumps(self.report(found)))
        work = self.carry_out(doing)
        if up.unfinished(up.journal(self.dir)) and work.signals.came:
            return  # a shutdown: `resumed` tells how it ended
        if work.cause and not work.touched and not spent:
            self.mem["began"] = before  # nothing was stopped, so it need not wait
        self.finish(doing, *self.outcome(work), str(work.made or ""), touched=work.touched)

    @staticmethod
    def outcome(work: Careful) -> tuple[str, str | None]:
        if work.status == 0:
            return "done", None
        if work.finished:  # and it would be undone after a reboot
            return "needs_person", "unwritten"
        if work.status == 3:
            return "needs_person", work.cause or "failed"
        if work.cause:
            return "refused", work.cause
        if work.went_back and work.task == "upgrade":
            return "went_back", "interrupted" if work.signals.came else "unhealthy"
        return "not_done", "interrupted" if work.signals.came else "failed"

    def carry_out(self, doing: dict) -> Careful:
        """All of the command comes from the notes of this program and of `prepare`."""
        action = doing["action"]
        args = {"backup": ("backup", "--to", str(self.to)),
                "upgrade": ("upgrade", "--image", doing.get("image"), "--to", str(self.to)),
                "back": ("rollback", doing.get("backup"))}[action]
        return self.upkeep(*args, by=doing["id"], kind=Careful, task=action, want=doing | {"to": self.to})

    def finish(self, doing: dict, result: str, reason: str | None, backup: str = "",
               touched: bool = False) -> None:
        action, now = doing["action"], self.host.now().strftime(STAMP)
        self.mem.pop("doing", None)
        made = Path((backup or backup_of(self.to, self.project, doing)) if "from" in doing and action == "upgrade" else
                    os.devnull)
        self.mem["last"] = {"id": doing["id"], "action": action, "result": result, "reason": reason, "at": now,
                            "lost": any(made.glob("replaced-*/lost*.txt"))}  # `up.LOST`, and what it is called then
        if result == "done" and action == "upgrade":
            if not (Path(backup) / up.MANIFEST).is_file():
                backup = backup_of(self.to, self.project, doing)
            self.mem["upgrade"] = {"id": doing["id"], "at": now, "backup": backup,
                                   "along": doing.get("after") or doing["along"],
                                   "version": shown(self.eyes.image_version(doing["from"])),
                                   "from": doing["from"], "image_id": doing["image_id"]}
        elif result == "done" and action == "back":
            self.mem["upgrade"] = None
        said = self.mem["refusals"] = self.refused_today()
        said[1] += result == "refused"
        if result != "refused" or touched or said[1] <= REFUSALS:
            self.say(f"{action} ({doing['id']}): {result}" + f", {reason}" * bool(reason) + ".")
            self.mem["to_record"] = [*self.mem.get("to_record", []), {
                "request": doing["id"], "action": action, "result": result, "reason": reason}][-REFUSALS:]
        self.save()

    def resumed(self) -> bool:
        """This program ended while it did something, and `settled` has mended what that left. How did it end? The
        journal knows (rule 1). Only if it could not be written, what runs has to say it."""
        doing, note = self.mem["doing"], up.journal(self.dir)
        begun = note.get("by") == doing["id"]
        if note.get("stage") == "person":  # or a journal that cannot be read
            self.finish(doing, "needs_person", "interrupted")
            return True
        if not self.is_settled() or self.starting:
            return False
        if begun or doing["action"] == "backup":  # an upgrade that was cut off ends with a rollback that is done
            fine = begun and note.get("status") == 0 and (note.get("action") == "rollback") == (
                doing["action"] == "back")
        else:
            fine = not self.eyes.unseen(self.wanted | set(up.USING), doing["image_id"])
        back = doing["action"] == "upgrade" and begun and "backup" in note
        self.finish(doing, "done" if fine else "went_back" if back else "not_done", None if fine else "interrupted",
                    str(note.get("backup", "")))
        return True

    def record(self, core: str) -> None:
        """Into the audit log. What cannot be written there now waits; the log on this machine has it already."""
        while waiting := self.mem.get("to_record"):
            if "written" not in (self.talk(core, RECORD, json.dumps(waiting[0])) or ""):
                return
            self.mem["to_record"] = waiting[1:]
            self.save()

    # -- the loop ---------------------------------------------------------------------------------------
    def end(self, *_) -> None:
        self.stop = True

    def run(self) -> int:
        self.begin()
        while not self.stop:
            self.turn()
            for _ in range(EVERY_S):
                if self.stop:
                    break
                self.host.sleep(1)
        return 0


# ---------------------------------------------------------------- the unit

def quoted(text: str, command: bool = False) -> str:
    """One word in a unit file. In a command `$` has a meaning too."""
    if re.search(r"[\x00-\x1f\x7f]", text):
        raise up.Stop("The path of this folder has a control character in it, which a unit file cannot hold.")
    text = text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return '"' + (text.replace("$", "$$") if command else text) + '"'


def unit(project: str, path: str) -> str:
    """KillMode: what podman starts for a container and leaves running, such as the process that holds its port, can be
    in the group of this service, and must not end with it. No NoNewPrivileges: rootless podman needs newuidmap.
    TimeoutStopSec: an upgrade that is told to stop goes back first. At a shutdown the service manager of the account
    has less time than that; then the journal says how to go on."""
    line = " ".join(quoted(w, True) for w in (sys.executable, "-I", str(ROOT / "scripts/server_helper.py"), "run",
                                              "--project", project))
    return MARK + f"""[Unit]
Description=SignalWeave server helper ({project})
StartLimitIntervalSec=0

[Service]
Type=exec
UMask=0077
Environment={quoted("PATH=" + path)}
ExecStart={line}
Restart=always
RestartSec=30
RestartPreventExitStatus={NO_INSTALL}
KillMode=process
TimeoutStopSec=900

[Install]
WantedBy=default.target
"""


def unit_path(host: Host, project: str) -> Path:
    return host.home() / ".config/systemd/user" / f"signalweave-server-{project}.service"


def systemctl(host: Host, *args: str) -> None:
    got = host.run(["systemctl", "--user", *args], timeout=60)
    if not got or got[0]:
        raise up.Stop(f"systemctl --user {args[0]} failed" + (f": {got[1].strip()}" if got else "") + ". Is there a "
                      "service manager for this account? Sign in as this user directly, not with su or sudo.")


def search_path() -> str:
    """Where this shell finds podman and podman-compose: the service manager can have a shorter one."""
    return ":".join(dict.fromkeys(d for d in os.environ.get("PATH", os.defpath).split(":") if d.startswith("/")))


def tell(host: Host, work: up.Upkeep, text: str) -> None:
    for c in work.containers("core"):
        if c["running"]:
            host.small(["podman", "exec", "-i", c["id"], "python", "-c", TALK], text)


def install(host: Host, out, project: str, env_file: Path, updates: bool | None = None, to: Path | None = None) -> int:
    work = up.Upkeep(host, out, project=project, env_file=env_file, root=ROOT)
    path, notes = unit_path(host, project), up.state_dir(host, project)
    with work.alone(work.env_file):  # the helper that runs does nothing meanwhile
        work.an_install()
        if path.exists() and not path.read_text().startswith(MARK):
            raise up.Stop(f"{path} is there and was not written by this script. Look at it first. Nothing was changed.")
        systemctl(host, "show-environment")
        note, conf = up.journal(notes), up.kept(notes / up.HELPER)
        updates = conf.get("updates") is True if updates is None else updates
        to = str(to.absolute()) if to else conf.get("to", str(ROOT / "backups"))
        if up.unfinished(note):
            if set(work.well) != set(up.USING):
                raise up.Stop("An upgrade or a way back did not end, and the server is not healthy. "
                              + (f"Go back first: {work.rollback_line(Path(note['backup']))}" if isinstance(
                                  note.get("backup"), str) else "Look at podman ps -a.") + " Nothing was changed.")
            env, runs = work.env, {c["image_id"] for c in work.containers(*up.USING)}
            if runs != {work.image_id(si.image_of(env))}:
                raise up.Stop(f"An upgrade or a way back did not end: {work.env_file} names {si.image_of(env)}, and "
                              "another version runs. The next start would take the one that is named. "
                              + (f"Go back first: {work.rollback_line(Path(note['backup']))}" if isinstance(
                                  note.get("backup"), str) else "Look at SW_IMAGE there.") + " Nothing was changed.")
            idle = sorted(names(note.get("ran")) - {c["service"] for c in work.containers() if c["running"]})
            work.say("Core and the dashboard are healthy, so what was left of an upgrade is settled."
                     + f" ATTENTION: {', '.join(idle)} ran before it and does not run now." * bool(idle))
            if isinstance(note.get("backup"), str):
                work.tell_lost(Path(note["backup"]))
        text = unit(project, search_path())
        notes.mkdir(mode=0o700, parents=True, exist_ok=True)
        notes.chmod(0o700)
        running = sorted({c["service"] for c in work.containers() if c["running"]} - {None})
        up.keep(notes / RUNNING, {"boot": host.boot(), "wanted": running, "seen": running, "starting": False})
        if note:
            up.keep(notes / up.JOURNAL, note | {"stage": "ended"})
            work.lost_was_told()
        up.keep(notes / up.HELPER, {"root": str(ROOT), "env_file": str(work.env_file), "updates": updates, "to": to})
        if not updates:
            tell(host, work, "null")  # or the dashboard would wait for it for some minutes
        path.parent.mkdir(parents=True, exist_ok=True)
        si.init_secrets.replace(path, text.encode(), 0o644)
        systemctl(host, "daemon-reload")
        systemctl(host, "enable", path.name)
        systemctl(host, "restart", path.name)
    work.say(f"Installed: {path.name}. After a reboot it starts what runs now or later: "
             + (", ".join(running) or "nothing yet, because the server is stopped") + ".")
    if updates:
        work.say("An admin can now ask for three things in the dashboard: a backup, the switch to a version that was "
                 "prepared here (python3 scripts/server_upkeep.py prepare" + work.same_flags() + "), and the way back. "
                 f"The backups are in {to}, and nobody deletes them but you. To end that: install --no-updates")
    else:
        work.say("The dashboard cannot ask it for anything. For that: python3 scripts/server_helper.py install "
                 "--updates" + work.same_flags())
    old = path.with_name("signalweave-server.service")
    if old.exists():
        work.say(f"ATTENTION: {old} is there too, perhaps made from the example of an older guide. Both would start "
                 f"the server: systemctl --user disable {old.name}")
    if not host.linger():
        work.say("ONE STEP IS LEFT, and it needs an administrator. Without it nothing starts before this account signs "
                 f"in, and the server ends when it signs out:\n  sudo loginctl enable-linger {account()}")
    return 0


def account() -> str:
    return up.quoted(pwd.getpwuid(os.getuid()).pw_name)


def remove(host: Host, out, project: str) -> int:
    path, notes = unit_path(host, project), up.state_dir(host, project)
    conf = up.kept(notes / up.HELPER)
    work = up.Upkeep(host, out, project=project, env_file=Path(conf.get("env_file", ROOT / "signalweave.env")),
                     root=ROOT)
    if not path.exists() and not conf:
        raise up.Stop(f"There is no helper for the project {project}. Nothing was changed.")
    if path.exists() and not path.read_text().startswith(MARK):
        raise up.Stop(f"{path} was not written by this script. Nothing was changed.")
    with work.alone(work.env_file):
        if path.exists():
            systemctl(host, "disable", "--now", path.name)
            path.unlink()
            systemctl(host, "daemon-reload")
        (notes / up.HELPER).unlink(missing_ok=True)
        with contextlib.suppress(up.Stop):
            tell(host, work, "null")
        note = up.journal(notes)
    work.say("The helper is removed. The server runs on, and does not start by itself after a reboot.")
    if up.unfinished(note):
        work.say("ATTENTION: an upgrade or a way back did not end" + (
            f". Go back first: {work.rollback_line(Path(note['backup']))}" if isinstance(note.get("backup"), str)
            else "."))
    work.say(f"Its notes and its log are still in {notes}. If linger was switched on only for this: "
             f"sudo loginctl disable-linger {account()}")
    return 0


def status(host: Host, out, project: str) -> int:
    path, notes = unit_path(host, project), up.state_dir(host, project)
    conf, note, ran = up.kept(notes / up.HELPER), up.journal(notes), up.kept(notes / RUNNING)
    if not conf:
        out.write(f"There is no helper for the project {project}. To have the server started after a reboot: "
                  "python3 scripts/server_helper.py install\n")
        return 1
    got = host.run(["systemctl", "--user", "is-active", path.name], timeout=60)
    active = bool(got) and got[0] == 0
    open_ = up.unfinished(note)
    if open_:
        with contextlib.suppress(si.NoLock):
            try:
                with si.alone(Path(conf["env_file"])):
                    pass
            except si.Busy:
                open_ = False  # somebody works on it now
    rows = [("helper", "runs" if active else f"does not run. Look at: systemctl --user status {path.name}"),
            ("without a sign-in", "yes" if host.linger() else
             f"no. An administrator has to run: sudo loginctl enable-linger {account()}"),
            ("after a reboot starts", ", ".join(sorted(names(ran.get("wanted")))) or "nothing: all of it was stopped"),
            ("the dashboard", "can ask for a backup, an upgrade and the way back" if conf.get("updates") is True else
             "cannot ask for anything (install --updates)"),
            ("prepared", str(up.kept(notes / up.PREPARED).get("version", "nothing"))),
            ("last command", ("" if note.get("action") not in COMMANDS else f"{note['action']}, ") + (
                "NOT FINISHED, see below" if open_ else "runs now" if up.unfinished(note) else "ended") if note else
             "none yet"),
            ("log", str(notes / LOG))]
    out.write("".join(f"  {what + ':':<23}{said}\n" for what, said in rows))
    if open_:
        out.write(Helper(host, project).ways_on(note) + "\n")
    untold = {p for d in (note.get("backup"), *Path(conf.get("to", ROOT / "backups")).glob(f"{project}-*")) if d
              for p in Path(d).glob(f"replaced-*/{up.LOST}")} if not up.unfinished(note) else ()
    for path in sorted(untold):
        out.write(f"  A WAY BACK PUT A SNAPSHOT IN PLACE, and what that does not have is not in the log yet: {path}\n")
    return 0 if active and host.linger() and not open_ and not untold else 1


def run(host: Host, out, project: str) -> int:
    if not up.kept(path := up.state_dir(host, project) / up.HELPER) and os.path.lexists(path):
        out.write(f"{path} cannot be read. It is tried again; or: server_helper.py install\n")
        return 1
    helper = Helper(host, project, out)
    if helper.conf.get("root") != str(ROOT):
        out.write(f"There is no install of the helper for {project} from this folder: server_helper.py install\n")
        return NO_INSTALL
    before = {s: signal.signal(s, helper.end) for s in up.SIGNALS}
    try:
        with si.alone(helper.dir):
            return helper.run()
    except (si.Busy, si.NoLock):
        out.write("Another helper of this project runs.\n")
        return 1
    finally:
        for s, h in before.items():
            signal.signal(s, h)


# ---------------------------------------------------------------- command line

def parse(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="action", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", default=si.PROJECT, help="compose project name (default signalweave)")
    add = sub.add_parser("install", parents=[common], help="start the server after a reboot; again: with new choices")
    add.add_argument("--env-file", type=Path, default=ROOT / "signalweave.env",
                     help="the settings file that init wrote (default ./signalweave.env)")
    add.add_argument("--updates", action=argparse.BooleanOptionalAction, default=None, help="whether an admin can ask "
                     "for a backup, a prepared version and the way back in the dashboard (default: as before, or no)")
    add.add_argument("--to", type=Path, metavar="DIR", help="where the backups of those are made (default ./backups)")
    for name, text in (("remove", "take it away again"), ("status", "whether it works, and what it would start"),
                       ("run", "what the unit runs")):
        sub.add_parser(name, parents=[common], help=text)
    a = ap.parse_args(argv)
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,40}", a.project):
        ap.error("project name: lowercase letters, digits, - and _")
    return a


def main(argv: list[str] | None = None, host: Host | None = None, out=None) -> int:
    a, host, out = parse(argv), host or Host(), out or sys.stdout
    before = os.umask(0o077)
    try:
        if a.action == "install":
            return install(host, out, a.project, a.env_file, a.updates, a.to)
        return {"remove": remove, "status": status, "run": run}[a.action](host, out, a.project)
    except (up.Stop, si.Unclear, OSError) as exc:
        out.write(f"{exc}\n")
        return 1
    finally:
        os.umask(before)


if __name__ == "__main__":
    sys.exit(main())
