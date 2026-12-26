#!/usr/bin/env python3
"""A small helper on the server (experimental, ADR-0042). It starts the server after a reboot, with nobody signed in.

    python3 scripts/server_helper.py install             # once, as the user who installed the server, without sudo
    python3 scripts/server_helper.py status
    python3 scripts/server_helper.py remove              # nothing starts by itself any more

`install` writes one systemd user unit and starts it. It runs with the rights of this account and no others. It listens
nowhere, and no container gets anything from it. For a start without a sign-in the account needs "linger", which only an
administrator can switch on: `install` prints that command and does not run it.

After a reboot it starts the containers that ran before, as they are. It makes none, downloads nothing, and leaves out
what somebody had stopped. If the power went in the middle of `server_upkeep.py upgrade` or `rollback`, it goes back to
the version before first. What it does is in ~/.local/state/signalweave/<project>/helper.log.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import pwd
import re
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import server_upkeep as up  # noqa: E402  (same directory)
import signalweave_init as si  # noqa: E402

ROOT = si.ROOT
RUNNING, LOG = "running.json", "helper.log"  # beside those of server_upkeep.py
EVERY_S = 15             # between two looks
STOPPED_S = 60           # so long it has to be stopped to count as stopped by somebody: a shutdown is over sooner
OFTEN_S, SELDOM_S = 600, 300  # a start that fails is tried again at each look for this long, then at this distance
GIVE_UP_S = 3600         # and no longer than this
ADDRESS_S = 1800         # so long the machine may take to get its address, before a way back is tried without it
TRIES = 3                # so often a way back may end without a result
AGAIN_S = 60             # between two of them
LOG_BYTES = 1_000_000    # then the log begins anew, and the one before is kept
FIRST = ("mqtt", "core", "api", "edge")  # the order of the start
MARK = "# Written by scripts/server_helper.py. `install` replaces it, `remove` deletes it.\n"
NO_INSTALL = 78          # exit status: nothing to do until somebody runs `install`


class Host(up.Host):
    """What else is asked of the machine."""

    def linger(self) -> bool:
        """Whether the services of this account run without a sign-in."""
        return (Path("/var/lib/systemd/linger") / pwd.getpwuid(os.getuid()).pw_name).exists()


class Log:
    """For the journal of systemd and for a file that stays readable without it."""

    def __init__(self, path: Path, now, out=None):
        self.path, self.now, self.out = path, now, out

    def write(self, text: str) -> None:
        lines = "".join(f"{self.now():%Y-%m-%dT%H:%M:%SZ} {line}\n" for line in text.splitlines() if line.strip())
        with contextlib.suppress(OSError, ValueError):
            if self.out:
                self.out.write(lines)
                self.out.flush()
        with contextlib.suppress(OSError):  # a full disk must not stop the server from starting
            if self.path.exists() and self.path.stat().st_size > LOG_BYTES:
                os.replace(self.path, f"{self.path}.1")
            with open(os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
                f.write(lines)

    def flush(self) -> None:
        pass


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
        self.said: set[str] = set()              # what need not be said at each look
        self.quiet: dict[str, float] = {}        # service: since when it does not run
        self.began = self.next = host.monotonic()
        self.look_again()

    def look_again(self) -> None:
        """For what is asked between the commands, which take a new one each."""
        self.eyes = up.Upkeep(self.host, self.log, project=self.project, env_file=self.env_file, root=ROOT)
        self.host.interrupted = lambda: False

    def say(self, text: str, once: bool = False) -> None:
        if not once or text not in self.said:
            self.log.write(text)
        if once:
            self.said.add(text)

    # -- what ran ---------------------------------------------------------------------------------------
    def begin(self) -> None:
        """At each start of this program. Another start of the machine: what ran before it is to be started."""
        got, boot = up.kept(self.dir / RUNNING), self.host.boot()
        self.wanted, self.seen = names(got.get("wanted")), names(got.get("seen"))
        self.starting = got.get("starting") is True
        if got.get("boot") != boot:
            self.seen, self.starting = set(), bool(self.wanted)
            self.say("The machine was started again. " + (
                f"What ran before: {', '.join(sorted(self.wanted))}." if self.wanted else "Nothing ran before."))
        self.written = None
        self.write()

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
        """Yields whether nobody else works on this server. While this is held, nobody can begin."""
        with contextlib.ExitStack() as held:
            try:
                held.enter_context(si.alone(self.env_file))
                free = True
            except (si.Busy, si.NoLock):
                free = False
            yield free

    def turn(self) -> None:
        """One look."""
        if not self.settled():
            self.quiet.clear()
            return
        try:
            found = self.eyes.containers()
        except up.Stop:  # podman does not say
            return
        if self.starting:
            self.start(found)
        else:
            self.watch(found)
        self.write()

    def watch(self, found: list[dict]) -> None:
        """Keep in mind what runs, and what somebody stopped. A command of server_upkeep.py stops things too, and so
        does a shutdown: neither counts."""
        running, now = {c["service"] for c in found if c["running"]} - {None}, self.host.monotonic()
        self.wanted |= running
        self.seen |= running
        gone = (self.wanted & self.seen) - running
        self.quiet = {s: self.quiet.get(s, now) for s in gone}
        if not any(now - since >= STOPPED_S for since in self.quiet.values()):
            return
        with self.alone() as free:
            if not free:
                self.quiet.clear()
                return
            try:
                running = {c["service"] for c in self.eyes.containers() if c["running"]}
            except up.Stop:
                return
            for s in sorted(s for s, since in self.quiet.items() if now - since >= STOPPED_S and s not in running):
                self.wanted.discard(s)
                self.seen.discard(s)
                self.say(f"{s} was stopped, so it will not be started after a reboot, until it has run again.")

    # -- the start after a reboot -----------------------------------------------------------------------
    def start(self, found: list[dict]) -> None:
        """The containers that ran before, as they are: compose would make new ones if the folder has changed, and could
        want an image that is not here."""
        now = self.host.monotonic()
        self.seen |= {c["service"] for c in found if c["running"]} & self.wanted
        left = [c for c in found if c["service"] in self.wanted - self.seen and not c["running"]]
        if missing := self.wanted - {c["service"] for c in found}:
            self.say(f"Without a container, so not started: {', '.join(sorted(missing))}.", once=True)
        left = [c for c in left if not self.needs_stopped(c, found)]
        if not left:
            self.starting = False
            self.say(f"Running: {', '.join(sorted(self.seen)) or 'nothing'}.")
            return
        if now - self.began > GIVE_UP_S:
            self.starting = False
            self.say(f"Not started, given up: {', '.join(sorted(c['service'] for c in left))}. Look at podman ps -a.")
            return
        if now < self.next:
            return
        left.sort(key=lambda c: (FIRST.index(c["service"]) if c["service"] in FIRST else len(FIRST), c["service"]))
        with self.alone() as free:
            if not free:
                return
            fine = self.eyes.ask("start", *(c["id"] for c in left), timeout=300) is not None
        what = ", ".join(c["service"] for c in left)
        self.say(f"Started: {what}." if fine else f"Could not be started yet: {what}. It is tried again.", once=True)
        now = self.host.monotonic()
        self.next = now if now - self.began < OFTEN_S else now + SELDOM_S

    def needs_stopped(self, container: dict, found: list[dict]) -> bool:
        """Whether podman would start something with it that somebody had stopped. It starts what a container needs."""
        by_id, look, known = {c["id"]: c for c in found}, [container["id"]], set()
        while look:
            ident = look.pop()
            if ident in known:
                continue
            known.add(ident)
            other = by_id.get(ident)
            if other and not other["running"] and other["service"] not in self.wanted:
                self.say(f"{container['service']} is not started: it needs {other['service']}, which was stopped.",
                         once=True)
                return True
            try:
                needs = json.loads(self.eyes.ask("inspect", "--format", "{{json .Dependencies}}", ident) or "null")
            except ValueError:
                needs = None
            look += [i for i in needs if isinstance(i, str)] if isinstance(needs, list) else []
        return False

    # -- a command that did not end ---------------------------------------------------------------------
    def settled(self) -> bool:
        """Whether no command of server_upkeep.py was cut off, or that is mended now."""
        note = up.journal(self.dir)
        if not up.unfinished(note):
            return True
        if note["stage"] == "person":
            self.for_a_person(note)
            return False
        mine = note.get("by") or note.get("boot") != self.host.boot()
        if not mine:  # somebody's command, which runs now or was ended by hand: they are there
            return False
        with self.alone() as free:
            if not free:
                return False
            if note["stage"] == "stopped":  # nothing else was done, so the containers are those of before
                self.say("A command had stopped the server and was cut off. The server is started as it was.")
                self.starting, self.seen, self.began = True, set(), self.host.monotonic()
                self.close(note, "ended")
                return True
        return self.go_back(note)

    def close(self, note: dict, stage: str) -> bool:
        """Whether that is on the disk now."""
        try:
            up.keep(self.dir / up.JOURNAL, note | {"stage": stage})
            return True
        except OSError as exc:
            self.say(f"{self.dir / up.JOURNAL} could not be written ({exc.strerror}).", once=True)
        if stage == "ended":
            with contextlib.suppress(OSError):
                (self.dir / up.JOURNAL).unlink()
        return False

    def for_a_person(self, note: dict) -> None:
        backup = note.get("backup")
        self.say("This server is not started or changed by itself, because an upgrade or a way back did not end well. "
                 + (f"In {ROOT}: {self.eyes.rollback_line(Path(backup))}" if isinstance(backup, str) else
                    "Look at podman ps -a.") + "\nWhen the server is in order again: "
                 "python3 scripts/server_helper.py install" + self.eyes.same_flags(), once=True)

    def go_back(self, note: dict) -> bool:
        """The upgrade, or the way back, was cut off after the first change: only a rollback makes one version of it."""
        now, tries = self.host.monotonic(), note.get("tries", 0)
        if now < self.next:
            return False
        try:
            env = self.eyes.settings()
            there = {c["service"] for c in self.eyes.containers()} - {None}
        except up.Stop as exc:
            self.say(str(exc), once=True)
            return False
        if up.along(ROOT, env, up.WRITTEN) != note.get("along"):
            self.say("The folder or the settings were changed since, so the way back is not begun by itself.")
        elif stopped := there - self.wanted:  # the way back starts everything
            self.say(f"The way back would also start what was stopped: {', '.join(sorted(stopped))}.")
        elif tries >= TRIES or not isinstance(note.get("backup"), str):
            self.say("The way back was tried and did not end.")
        else:
            if away := [a for a in si.binds_of(env) if a not in (si.LOOPBACK, "0.0.0.0", "localhost")
                        and not self.host.own_address(a)]:
                self.say(f"Waiting for this machine to have the address {away[0]}.", once=True)
                if now - self.began < ADDRESS_S:
                    return False
            if not self.close(note | {"tries": tries + 1}, note["stage"]):  # nor could the rollback write to it
                return False
            self.say("An upgrade or a way back was cut off. Going back to the version before it.")
            work = self.upkeep("rollback", note["backup"], by=note.get("by") or "start")
            if self.stop:
                return False
            if work.status == 1 and self.runs(note["backup"]):  # it had ended, only the journal did not say so
                self.close(note, "ended")
            if not up.unfinished(up.journal(self.dir)):
                self.say("The version before the upgrade runs again.")
                self.starting, self.seen = False, set(self.wanted)
                return True
            self.next = self.host.monotonic() + AGAIN_S
            return False
        self.close(note, "person")
        return False

    def runs(self, backup: str) -> bool:
        """Whether the server runs the version of this backup, whole and healthy."""
        ident = up.kept(Path(backup) / up.MANIFEST).get("image_id")
        try:
            return bool(ident) and self.eyes.wait_healthy(up.USING, 0) and not self.eyes.other_image(
                ident) and self.eyes.image_id(si.image_of(self.eyes.settings())) == ident
        except up.Stop:
            return False

    def upkeep(self, action: str, *more: str, by: str, kind=up.Upkeep) -> up.Upkeep:
        """Run a command of server_upkeep.py, with its own lock, checks and way back. A signal ends that one first."""
        made: list = []

        def make(*a, **k):
            made.append(kind(*a, **k))
            made[0].by = by
            return made[0]
        status = up.main([action, *more, "--project", self.project, "--env-file", str(self.env_file)], self.host,
                         self.log, make)
        made[0].status = status
        self.stop |= made[0].signals.came
        self.look_again()
        return made[0]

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
    TimeoutStopSec: an upgrade that is told to stop goes back first."""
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


def install(host: Host, out, project: str, env_file: Path) -> int:
    work = up.Upkeep(host, out, project=project, env_file=env_file, root=ROOT)
    path, notes = unit_path(host, project), up.state_dir(host, project)
    with work.alone(work.env_file):  # the helper that runs does nothing meanwhile
        work.an_install()
        if path.exists() and not path.read_text().startswith(MARK):
            raise up.Stop(f"{path} is there and was not written by this script. Look at it first. Nothing was changed.")
        systemctl(host, "show-environment")
        note = up.journal(notes)
        if up.unfinished(note):
            if set(work.well) != set(up.USING):
                raise up.Stop("An upgrade or a way back did not end, and the server is not healthy. "
                              + (f"Go back first: {work.rollback_line(Path(note['backup']))}" if isinstance(
                                  note.get("backup"), str) else "Look at podman ps -a.") + " Nothing was changed.")
            work.say("The server is healthy, so what was left of an upgrade is settled.")
        text = unit(project, search_path())
        notes.mkdir(mode=0o700, parents=True, exist_ok=True)
        notes.chmod(0o700)
        running = sorted({c["service"] for c in work.containers() if c["running"]} - {None})
        up.keep(notes / RUNNING, {"boot": host.boot(), "wanted": running, "seen": running, "starting": False})
        if note:
            up.keep(notes / up.JOURNAL, note | {"stage": "ended"})
        up.keep(notes / up.HELPER, {"root": str(ROOT), "env_file": str(work.env_file)})
        path.parent.mkdir(parents=True, exist_ok=True)
        si.init_secrets.replace(path, text.encode(), 0o644)
        systemctl(host, "daemon-reload")
        systemctl(host, "enable", path.name)
        systemctl(host, "restart", path.name)
    work.say(f"Installed: {path.name}. After a reboot it starts what runs now or later: "
             + (", ".join(running) or "nothing yet, because the server is stopped") + ".")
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
    rows = [("helper", "runs" if active else f"does not run. Look at: systemctl --user status {path.name}"),
            ("without a sign-in", "yes" if host.linger() else
             f"no. An administrator has to run: sudo loginctl enable-linger {account()}"),
            ("after a reboot starts", ", ".join(sorted(names(ran.get("wanted")))) or "nothing: all of it was stopped"),
            ("last command", {"ended": "ended", "person": "DID NOT END WELL, somebody has to look",
                              "stopped": "runs, or was cut off", "switching": "runs, or was cut off"}.get(
                                  note.get("stage"), "none yet")),
            ("log", str(notes / LOG))]
    out.write("".join(f"  {what + ':':<23}{said}\n" for what, said in rows))
    return 0 if active and host.linger() and note.get("stage") != "person" else 1


def run(host: Host, out, project: str) -> int:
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
            return install(host, out, a.project, a.env_file)
        return {"remove": remove, "status": status, "run": run}[a.action](host, out, a.project)
    except (up.Stop, si.Unclear, OSError) as exc:
        out.write(f"{exc}\n")
        return 1
    finally:
        os.umask(before)


if __name__ == "__main__":
    sys.exit(main())
