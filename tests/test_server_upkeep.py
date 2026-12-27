"""scripts/server_upkeep.py with a faked podman. `podman run` really runs the command, with /data and /backup mapped to
temporary directories, so the snapshot tool, the copies and the way back are the real ones. The real stack is in
tests/server_upkeep_smoke.sh."""
import fcntl
import io
import json
import os
import re
import runpy
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import traceback
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService
from signalweave_events import make_event

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import server_upkeep as su  # noqa: E402 - as the scripts import each other, so that there is one of it, whichever test comes first

pytestmark = [pytest.mark.sqlite_only(reason="SQLite file operations; the command refuses PostgreSQL"),
              pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")]
NOW = datetime(2026, 1, 6, tzinfo=timezone.utc)
PW = "correct horse battery"
OLD, NEW = "signalweave:local", "signalweave:new"
READS = {"ps", "inspect", "image inspect", "image exists", "container exists", "volume inspect", "exec", "logs", "run",
         "info"}


def event(n):
    return make_event(sensor_id="wx", node_id="porch", event_type="weather.observation", adapter="test",
                      when=NOW + timedelta(minutes=n), synthetic=True, metadata={"temp_c": n % 30, "raining": False})


def python(argv):
    """`python <argv>` in a process of its own, as (exit status, output). It is a fork of this one, which has loaded
    everything already: a new interpreter for each of a thousand steps took more than half the time of this file."""
    with tempfile.TemporaryFile("w+") as out, tempfile.TemporaryFile("w+") as err:
        pid = os.fork()
        if not pid:
            code = 1
            try:
                for s in su.SIGNALS:
                    signal.signal(s, signal.SIG_DFL)
                sys.stdout, sys.stderr = out, err
                sys.argv = argv if argv[0] != "-c" else ["-c", *argv[2:]]
                if argv[0] == "-c":
                    exec(compile(argv[1], "<string>", "exec"), {"__name__": "__main__"})
                else:
                    runpy.run_path(argv[0], run_name="__main__")
                code = 0
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1 if exc.code else 0
                if isinstance(exc.code, str):
                    err.write(exc.code + "\n")
            except BaseException:
                traceback.print_exc(file=err)
            finally:
                try:
                    out.flush()
                    err.flush()
                finally:
                    os._exit(code)
        status = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        out.seek(0)
        err.seek(0)
        return status, out.read() + err.read()


class Podman(su.Host):
    """One project. An image is (id, version, healthy, what it does to the database when it starts)."""

    project = "signalweave"
    pinned = su.si.broker_pin(su.ROOT)[0]  # what compose takes if the settings name none

    def __init__(self, tmp):
        self.tmp, self.volume, self.argv, self.clock = tmp, tmp / "volume", [], 0.0
        self.images = {OLD: ("1" * 64, None, True, None), NEW: ("2" * 64, "new", True, None),
                       "broker": ("9" * 64, None, True, None)}
        self.services: dict[str, dict] = {}
        self.busy_volume, self.fail, self.volumes, self.started, self.made = "", {}, set(), 0, 0
        self.labels: dict[str, str] = {}
        self.git = {"rev-parse": "a" * 12, "status": ""}
        self.boot_id = "boot-1"

    def which(self, name):
        return None if name == "docker" else f"/fake/{name}"

    def home(self):
        return self.tmp / "home"

    def boot(self):
        return self.boot_id

    def now(self):
        return NOW + timedelta(seconds=self.clock)

    def monotonic(self):
        return self.clock

    def sleep(self, s):
        self.clock += s

    def port_free(self, addr, port):
        return port != 1

    def ident(self, name):
        name = name.removeprefix("localhost/")  # podman finds both
        if name == self.pinned:
            name = "broker"
        return next((n for n, v in self.images.items() if name in (n.removeprefix("localhost/"), v[0])), None)

    def part(self, what):
        """Between two containers of one command: podman and podman-compose do one after the other."""

    def make(self, image, full, running):
        """As podman-compose 1.6.0 (seen): a broker of the same image stays. The others are stopped, removed, made with
        ids of their own, the edge first, and started."""
        self.made += 1
        order = [*(["edge"] if full else []), "core", "api"]
        if "mqtt" not in self.services:
            self.part("create mqtt")
            self.services["mqtt"] = {"id": f"mqtt-{self.made}", "running": False, "image": "broker"}
        for s in ("api", "core", "edge") if running else ():
            if self.services.get(s, {}).get("running"):
                self.part(f"stop {s}")
                self.services[s]["running"] = False
        for s in ("api", "core", "edge"):
            if s in self.services:
                self.part(f"remove {s}")
                del self.services[s]
        for s in order:
            self.part(f"create {s}")
            self.services[s] = {"id": f"{s}-{self.made}", "running": False, "image": image}
        for s in ("mqtt", *order) if running else ():
            if not self.services[s]["running"]:
                self.part(f"start {s}")
                self.services[s]["running"] = True

    def container(self, ident):
        return next(c for s, c in self.services.items() if c.get("id", s) == ident)

    def begin(self, image, full=False):
        self.started += 1
        act = self.images[image][3]
        self.make(image, full, True)
        if act:
            act(self.volume / "core.db")

    def run(self, cmd, timeout=15, input=None, env=None, cwd=None):
        if cmd[0] in ("openssl",):
            return super().run(cmd, timeout)
        self.argv.append(list(cmd))
        if cmd[0] == "podman-compose":
            self.project = cmd[cmd.index("-p") + 1] if "-p" in cmd else "signalweave"
        for word, do in list(self.fail.items()):
            if word in " ".join(cmd):
                got = do(self)
                if got is not None:
                    return got
        if cmd[0] == "git":
            return 0, self.git[cmd[3]] + "\n"
        if cmd[0] == "podman-compose":
            image, full = self.ident(env["SW_IMAGE"]), "full" in cmd
            if "--no-start" not in cmd:
                self.begin(image, full)
            else:
                self.make(image, full, False)
            return 0, ""
        assert cmd[0] == "podman", cmd
        verb = cmd[1] if cmd[1] not in ("image", "volume", "container") else " ".join(cmd[1:3])
        last = cmd[-1]
        if verb == "ps":
            busy = [{"Id": self.busy_volume, "State": "running"}] if self.busy_volume else []
            only = su.USING if "volume=" in cmd[4] else tuple(self.services)
            if "project=" in cmd[4] and not cmd[4].endswith(f"project={self.project}"):
                only = ()  # those of another one
            found = [{"Id": c.get("id", s), "Names": [c.get("name", f"{self.project}_{s}_1")],
                      "State": "running" if c["running"] else "exited", "Image": c["image"],
                      "ImageID": self.images[c["image"]][0], "Labels": {
                          "com.docker.compose.service": c.get("service", s)}}
                     for s, c in self.services.items() if s in only]
            return 0, json.dumps(found + (busy if only == su.USING else []))
        if verb == "container exists":
            return (0 if last in [f"{self.project}_{s}_1" for s in self.services] else 1), ""
        if verb == "image exists":
            return (0 if self.ident(last) else 1), ""
        if verb == "image inspect":
            name = self.ident(last)
            if not name:
                return 125, "no such image"
            version = self.images[name][1]
            return 0, self.images[name][0] if ".Id" in cmd[4] else json.dumps(
                [f"SW_VERSION={version}"] if version else [])
        if verb == "volume inspect":
            if "--format" in cmd:
                return 0, self.labels.get(last, "")
            return (0, "{}") if last in self.volumes else (125, "no such volume")
        if verb == "volume create" and last in self.volumes:
            return 125, "Error: volume already exists"
        if verb == "volume create":
            self.volumes.add(last)
            self.labels[last] = next(a.partition("=")[2] for a in cmd if a.startswith(su.RESTORED))
            self.volume = self.tmp / last
            self.volume.mkdir()
            return 0, last
        if verb == "volume rm":
            self.volumes.discard(last)
            shutil.rmtree(self.volume)
            return 0, ""
        if verb == "inspect":
            if "Env" in cmd[3]:
                return 0, json.dumps(["SW_DB_PATH=/data/core.db"])
            c = self.container(last)
            fine = self.images[c["image"]][2]
            return 0, f"running {'healthy' if fine else 'unhealthy'}" if c["running"] else "exited "
        if verb == "stop":
            for s in cmd[4:]:
                self.part(f"stop {s}")
                self.container(s)["running"] = False
            return 0, ""
        if verb == "start":
            self.started += 1
            for s in cmd[2:]:
                self.part(f"start {s}")
                self.container(s)["running"] = True
            return 0, ""
        if verb == "exec":
            return 0, f"version {self.images[self.services['api']['image']][1] or '-'}\n"
        if verb == "tag":
            self.images[last] = self.images[self.ident(cmd[2])]
            return 0, ""
        if verb == "build":
            tag = cmd[cmd.index("-t") + 1]
            if "stale" in self.git:  # podman's cache once gave the version of an earlier build
                self.images[tag] = ("3" * 64, "earlier", True, None)
                return 0, ""
            self.images[tag] = ("3" * 64, tag.partition(":")[2], True, None)
            return 0, ""
        if verb == "logs":
            return 0, "a log line\n"
        if verb == "rm":
            return 0, ""
        assert verb == "run", cmd
        return self.box(cmd)

    def box(self, cmd):
        assert "--network none" in " ".join(cmd) and "--pull never" in " ".join(cmd)
        maps, i = {}, 2
        while cmd[i].startswith("-"):
            if cmd[i] == "-v":
                src, dst, _ = cmd[i + 1].split(":")
                maps[dst] = str(self.volume) if src.endswith("_core-data") else src
            i += 1 if cmd[i] in ("--rm", "--read-only") else 2
        argv = cmd[i + 1:]
        maps["/app/scripts/core_snapshot.py"] = str(ROOT / "scripts/core_snapshot.py")
        if argv[0] == "test":
            return 0, ""
        assert "/data" not in maps or su.PROBE in argv or not any(c["running"] for s, c in self.services.items()
                                                                         if s in su.USING), \
            "the database is touched while the server runs"
        argv = [a.replace('pwd.getpwnam("signalweave")', "pwd.getpwuid(os.getuid())") for a in argv]
        for dst in sorted(maps, key=len, reverse=True):
            argv = [a.replace(dst, maps[dst]) for a in argv]
        return python(argv[1:])


def store(path, numbers, marker=None):
    core = CoreService(str(path), node_rate=0)
    for n in numbers:
        assert core.ingest(json.dumps(event_of[n].to_dict()), NOW + timedelta(minutes=n)) == "accepted"
    core.close()
    if marker:
        with closing(sqlite3.connect(path)) as db:
            db.execute("UPDATE settings SET value=? WHERE key='schema_version'", (str(marker),))
            db.commit()


event_of = {n: event(n) for n in range(20)}


def ids(path):
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        return {r[0] for r in db.execute("SELECT event_id FROM events")}


def expected(*numbers):
    return {event_of[n].event_id for n in numbers}


@pytest.fixture(autouse=True)
def no_real_fsync(monkeypatch):
    """Thousands of small files are written here, and none has to survive a power cut."""
    monkeypatch.setattr(os, "fsync", lambda fd: None)


@pytest.fixture(scope="module")
def installed(tmp_path_factory):
    """The data and the secrets of a server, made once: every test gets a copy."""
    d = tmp_path_factory.mktemp("installed")
    (d / "volume").mkdir()
    store(d / "volume" / "core.db", range(5))
    AuthStore(str(d / "volume" / "auth.db")).set_user("ada", PW, "admin")
    su.init_secrets.init(d / "secrets", ["porch"], ["192.168.1.50"])
    return d


@pytest.fixture
def server(tmp_path, installed):
    h = Podman(tmp_path)
    shutil.copytree(installed, tmp_path, dirs_exist_ok=True)
    h.volumes.add("signalweave_core-data")
    (tmp_path / "signalweave.env").write_text(f"SW_SECRETS={tmp_path / 'secrets'}\nSW_API_PORT=8443\n")
    h.begin(OLD)
    h.started = 0
    return h


def cli(h, action, *extra, env="signalweave.env"):
    out = io.StringIO()
    args = [action, *map(str, extra), "--env-file", str(h.tmp / env), "--wait", "20"]
    if action in ("backup", "upgrade"):
        args += ["--to", str(h.tmp / "backups")]
    code = su.main(args, host=h, out=out)
    return code, out.getvalue()


def backups(h):
    d = h.tmp / "backups"
    return sorted(d.iterdir()) if d.is_dir() else []


def running(h):
    return all(c["running"] for c in h.services.values())


def tree(root):
    return {str(p.relative_to(root)): (p.lstat().st_mtime_ns, p.read_bytes() if p.is_file() else b"")
            for p in sorted(root.rglob("*"))}


def verbs(h):
    return {" ".join(a[1:3]) if a[1] in ("image", "volume", "container") else a[1] for a in h.argv if a[
        0] == "podman"} | {a[0] for a in h.argv if a[0] not in ("podman", "git")}


# ------------------------------------------------------------------------------------------------ backup

def test_a_backup_is_complete_private_and_leaves_the_server_running(server):
    code, text = cli(server, "backup")
    assert code == 0 and "5 events, 1 accounts" in text and running(server) and server.started == 1
    (made,) = backups(server)
    assert ids(made / "core.db") == ids(server.volume / "core.db") == expected(*range(5))
    for p in [made.parent, made, *made.rglob("*")]:
        assert stat.S_IMODE(p.stat().st_mode) == (0o700 if p.is_dir() else 0o600), p
    have = {str(p.relative_to(server.tmp / "secrets")): p.read_bytes()
            for p in (server.tmp / "secrets").rglob("*") if p.is_file()}
    assert have == {str(p.relative_to(made / "secrets")): p.read_bytes()
                    for p in (made / "secrets").rglob("*") if p.is_file()} and "ca.key" in have
    assert (made / "settings.env").read_bytes() == (server.tmp / "signalweave.env").read_bytes()


def test_no_secret_is_printed_passed_as_an_argument_or_in_the_manifest(server):
    _, text = cli(server, "backup")
    (made,) = backups(server)
    shown = text + json.dumps(server.argv) + (made / "backup.json").read_text()
    values = [ln for p in (server.tmp / "secrets").rglob("*") if p.is_file() and (
        p.suffix in (".password", ".key") or p.name in ("metrics-token", "passwd"))
        for ln in p.read_text().splitlines() if len(ln) > 20 and not ln.startswith("-----")]
    assert len(values) > 8 and not [v for v in values if v in shown]


def test_the_next_run_takes_the_unfinished_copies_out_of_killed_runs(server):
    """A copy can hold single taps of a count check, which may not be kept for a day (ADR-0030). The rest stays."""
    assert cli(server, "backup")[0] == 0
    (good,) = backups(server)
    good = good.rename(good.with_name("signalweave-20260102T000000Z"))  # the next one can be in the same second
    before = {p for p in good.rglob("*")}
    killed = server.tmp / "backups" / "signalweave-20260101T000000Z"
    old, used, new = (killed / f".sw-copy-{name}" for name in ("old", "used", "new"))
    check = good / "replaced-20260101T000000Z" / ".sw-copy-check"  # of a rollback
    for d in (old, used, new, check):
        d.mkdir(parents=True)
        (d / "core.db").write_bytes(b"x")
        if d != new:
            os.utime(d, (d.stat().st_mtime - 60,) * 2)
    (killed / "secrets").mkdir()
    fd = os.open(used, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        code, text = cli(server, "backup", "--dry-run")
        assert code == 0 and f"would: remove an unfinished copy, unless a run is using it: {old}" in text
        assert old.exists() and check.exists()
        code, text = cli(server, "backup")
    finally:
        os.close(fd)
    assert code == 0 and text.count("not a usable backup") == 1
    assert not old.exists() and not check.exists() and used.exists() and new.exists() and (killed / "secrets").exists()
    assert [d for d in (old, used, new, check) if f"It is still there, in use or not removable: {d}" in text] == [
        used, new]
    assert before <= {p for p in good.rglob("*")}


def test_the_unfinished_copy_of_another_project_stays(server):
    left = server.tmp / "backups" / "signalweave-test-20260101T000000Z" / ".sw-copy-a"
    left.mkdir(parents=True)
    os.utime(left, (left.stat().st_mtime - 60,) * 2)
    code, text = cli(server, "backup")
    assert code == 0 and left.exists() and "signalweave-test" not in text


def test_too_little_space_after_a_clean_up_does_not_say_that_nothing_was_changed(server):
    left = server.tmp / "backups" / "signalweave-20260101T000000Z" / ".sw-copy-a"
    left.mkdir(parents=True)
    os.utime(left, (left.stat().st_mtime - 60,) * 2)
    server.free_bytes = lambda path: 1
    code, text = cli(server, "backup")
    assert code == 1 and not left.exists()
    assert "Not enough free space" in text and "No backup was made." in text and "Nothing was changed" not in text


def test_an_unfinished_copy_that_cannot_be_removed_is_named(server, monkeypatch):
    left = server.tmp / "backups" / "signalweave-20260101T000000Z" / ".sw-copy-a"
    left.mkdir(parents=True)
    os.utime(left, (left.stat().st_mtime - 60,) * 2)

    def refuse(path, *a, real=su.shutil.rmtree, **k):
        if Path(path) == left:
            raise PermissionError(13, "no")
        return real(path, *a, **k)
    monkeypatch.setattr(su.shutil, "rmtree", refuse)
    code, text = cli(server, "backup")
    assert code == 0 and f"not removable: {left}" in text


def test_a_backup_that_fails_halfway_is_removed_and_the_server_started_again(server):
    with closing(sqlite3.connect(server.volume / "auth.db")) as db:
        db.execute("INSERT INTO users VALUES ('broken', 'viewer', x'00', x'00')")
        db.commit()
    code, text = cli(server, "backup")
    assert code == 1 and "accounts was not made: Refused: an account record is not usable" in text
    assert backups(server) == [] and running(server) and server.started == 1
    assert any("recover" in a and "/data/core.db" in a for a in server.argv)  # the events had been copied


@pytest.mark.parametrize("how", [KeyboardInterrupt, su.Interrupted])
def test_an_interrupted_backup_starts_the_server_again(server, how):
    def stop(_):
        server.fail.clear()
        raise how
    server.fail["recover /data/auth.db"] = stop
    code, text = cli(server, "backup")
    assert code == 1 and "Interrupted" in text and running(server) and backups(server) == []


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("step", ["podman stop", "podman start", "podman ps"])
def test_a_signal_while_the_server_stops_or_starts_waits_until_that_is_done(server, step, sig):
    """Killing `podman start` leaves containers half started, so the signal must not reach it."""
    def press(h):
        if step == "podman ps" and not h.started:  # there: while it waits for the health checks
            return None
        h.fail.clear()
        os.kill(os.getpid(), sig)
        os.kill(os.getpid(), signal.SIGTERM)  # a lost session can send more than one
        return None
    server.fail[step] = press
    before = [signal.getsignal(s) for s in su.SIGNALS]
    code, text = cli(server, "backup")
    assert code == 1 and "Interrupted. The server is as it was." in text
    assert running(server) and server.started == 1 and backups(server) == []
    assert [signal.getsignal(s) for s in su.SIGNALS] == before


def test_a_second_signal_does_not_stop_the_way_back(server):
    def press(h):
        h.fail.clear()
        h.fail["podman rm"] = lambda _: os.kill(os.getpid(), signal.SIGHUP)
        os.kill(os.getpid(), signal.SIGINT)
    server.fail["recover /data/auth.db"] = press
    code, text = cli(server, "backup")
    assert code == 1 and "Interrupted" in text and running(server) and backups(server) == []


def test_an_interrupt_does_not_hide_that_the_server_did_not_come_back(server):
    def broken(h):
        h.images[OLD] = (*h.images[OLD][:2], False, None)
        os.kill(os.getpid(), signal.SIGINT)
    server.fail["podman start"] = broken
    code, text = cli(server, "backup")
    assert code == 3 and "NEEDS ATTENTION" in text and "as it was" not in text


def times(n, answer=(125, "Error: no")):
    """Fail the first n times, then work."""
    left = [n]

    def do(_):
        left[0] -= 1
        return answer if left[0] >= 0 else None
    return do


@pytest.mark.parametrize("n", [1, 5])
def test_podman_ps_that_fails_while_waiting_does_not_cost_the_backup(server, n):
    fails = times(n)
    server.fail["podman ps -a"] = lambda h: fails(h) if h.started else None
    code, text = cli(server, "backup")
    assert code == 0 and running(server) and (backups(server)[0] / "backup.json").exists(), text


def test_podman_ps_that_fails_after_a_failed_copy_does_not_leave_the_server_stopped(server):
    server.fail["recover /data/auth.db"] = lambda _: (1, "Refused: x.")
    server.fail["podman ps -a"] = lambda h: None if running(h) else (125, "Error: no")
    code, text = cli(server, "backup")
    assert code == 1 and running(server) and "Nothing was changed" not in text


def test_podman_start_is_tried_again(server):
    server.fail["podman start"] = times(2)
    assert cli(server, "backup")[0] == 0 and running(server)


def test_a_terminal_that_went_away_does_not_stop_the_restart(server):
    class Gone(io.StringIO):
        def write(self, s):
            raise OSError(5, "gone")
    assert su.main(["backup", "--env-file", str(server.tmp / "signalweave.env"), "--to", str(server.tmp / "backups")],
                   host=server, out=Gone()) == 0
    assert running(server)


def test_an_existing_backup_is_never_overwritten(server):
    assert cli(server, "backup")[0] == 0
    before, server.clock = tree(server.tmp / "backups"), 0.0
    code, text = cli(server, "backup")
    assert code == 1 and "never overwritten" in text and tree(server.tmp / "backups") == before and running(server)


def test_a_stopped_server_is_backed_up_and_left_stopped(server):
    for c in server.services.values():
        c["running"] = False
    code, text = cli(server, "backup")
    assert code == 0 and "left stopped" in text and not running(server)


def test_a_journal_left_by_a_killed_core_is_in_the_backup(server):
    live = CoreService(str(server.volume / "core.db"), node_rate=0)
    live.ingest(json.dumps(event_of[9].to_dict()), NOW + timedelta(minutes=9))
    assert (server.volume / "core.db-wal").stat().st_size
    assert cli(server, "backup")[0] == 0
    live.close()
    assert event_of[9].event_id in ids(backups(server)[0] / "core.db")


def test_a_core_killed_in_a_transaction_can_be_backed_up(server):
    """The -shm file that a kill leaves shows that the end of the journal was never committed."""
    code = ("import sqlite3, sys, time; db = sqlite3.connect(sys.argv[1]); db.execute('PRAGMA cache_size=2')\n"
            "for n in range(200): db.execute('INSERT INTO settings VALUES (?, ?)', (f'k{n}', 'v' * 900))\n"
            "print('written', flush=True); time.sleep(60)")
    child = subprocess.Popen([sys.executable, "-c", code, str(server.volume / "core.db")], stdout=subprocess.PIPE)
    assert child.stdout.readline() == b"written\n"
    child.kill()
    child.wait()
    child.stdout.close()
    assert (server.volume / "core.db-wal").stat().st_size and (server.volume / "core.db-shm").exists()
    code, text = cli(server, "backup")
    assert code == 0 and "INCOMPLETE" not in text and ids(backups(server)[0] / "core.db") == expected(*range(5)), text


def test_a_server_that_does_not_come_back_is_said_and_the_backup_is_kept(server):
    def broken(h):
        h.images[OLD] = (*h.images[OLD][:2], False, None)
    server.fail["podman start"] = broken
    code, text = cli(server, "backup")
    assert code == 3 and "NEEDS ATTENTION" in text and (backups(server)[0] / "backup.json").exists()


def test_refusals_change_nothing(server):
    before = tree(server.volume)
    link = server.tmp / "secrets" / "link"
    link.symlink_to("ca.crt")
    assert "holds a link" in cli(server, "backup")[1]
    link.unlink()
    server.busy_volume = "other"
    code, text = cli(server, "backup")
    assert code == 1 and "Something else still uses the data volume" in text and running(server)
    server.busy_volume = ""
    fd = os.open(server.tmp / "secrets", os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    assert "Another server_upkeep.py" in cli(server, "backup")[1]
    os.close(fd)
    assert "no settings file" in cli(server, "backup", env="none.env")[1]
    assert "no volume other_core-data" in cli(server, "backup", "--project", "other")[1]
    assert backups(server) == [] and tree(server.volume) == before


@pytest.mark.parametrize("where", ["settings", "container"])
def test_a_postgresql_server_is_refused(server, where):
    address = "postgresql://sw:hunter2hunter2@db/sw"
    if where == "settings":
        with (server.tmp / "signalweave.env").open("a") as f:
            f.write(f"SW_DB_PATH={address}\n")
    else:
        server.fail["{{json .Config.Env}} core"] = lambda _: (0, json.dumps([f"SW_DB_PATH={address}"]))
    for action in ("backup", "upgrade"):
        code, text = cli(server, action)
        assert code == 1 and "PostgreSQL" in text and "nothing was changed" in text and "hunter2" not in text
    assert not verbs(server) & {"stop", "start", "run", "build", "podman-compose"}


@pytest.mark.parametrize("action", ["backup", "upgrade", "rollback", "restore"])
def test_a_dry_run_changes_nothing(server, action):
    extra = []
    if action in ("rollback", "restore"):
        cli(server, "upgrade", "--image", NEW)
        extra = [backups(server)[0]]
        if action == "restore":
            extra += ["--project", "second", "--secrets", server.tmp / "s2"]
            server.services = {}
    server.argv.clear()
    before = tree(server.tmp)
    code, text = cli(server, action, *extra, "--dry-run", env="new.env" if action == "restore" else "signalweave.env")
    assert code == 0 and text.count("would: ") >= 4 and "Dry run: nothing was changed." in text
    assert tree(server.tmp) == before and running(server) and verbs(server) <= READS
    assert not any(su.OWN_TOOL in a for a in server.argv if "test" not in a)


# ------------------------------------------------------------------------------------------------ upgrade

def test_an_upgrade_runs_the_new_image_and_keeps_everything(server):
    secrets = tree(server.tmp / "secrets")
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 0 and "reports version new" in text and server.services["core"]["image"] == NEW
    assert su.si.read_env(server.tmp / "signalweave.env")["SW_IMAGE"] == NEW
    assert ids(server.volume / "core.db") == expected(*range(5)) and tree(server.tmp / "secrets") == secrets
    manifest = json.loads((backups(server)[0] / "backup.json").read_text())
    assert manifest["image"] == OLD and manifest["events"] == 5


def test_an_upgrade_builds_a_tag_for_this_source_and_never_reuses_the_old_one(server):
    code, text = cli(server, "upgrade")
    version = su.si.source_version(server)
    assert code == 0 and re.fullmatch(r"[0-9.]+-a{12}", version)
    assert server.services["api"]["image"] == f"signalweave:{version}" and server.images[OLD][0] == "1" * 64
    server.clock += 5
    code, text = cli(server, "upgrade")
    assert code == 0 and "already runs" in text and len(backups(server)) == 1
    server.git["status"] = " M apps/x.py"  # not committed: a name of its own each time
    assert re.fullmatch(r"[0-9.]+-a{12}-\d{8}T\d{6}", su.si.source_version(server))


def test_a_built_image_with_the_version_of_another_build_is_refused(server):
    server.git["stale"] = True
    code, text = cli(server, "upgrade")
    assert code == 1 and "does not carry the version" in text and backups(server) == [] and server.started == 0


def test_an_image_that_was_refused_is_not_used_by_the_next_try(server):
    server.git["stale"] = True
    for _ in range(2):  # the tag is there from the first try
        code, text = cli(server, "upgrade")
        assert code == 1 and "does not carry the version" in text and server.started == 0, text
    name = f"signalweave:{su.si.source_version(server)}"
    code, text = cli(server, "upgrade", "--image", name)
    assert code == 1 and "is another one than its name says" in text and server.started == 0, text
    del server.git["stale"]
    code, text = cli(server, "upgrade")
    assert code == 0 and f"reports version {name.partition(':')[2]}" in text, text
    assert "--no-cache" in [a for a in server.argv if a[1] == "build"][-1]


def test_a_restore_does_not_use_a_refused_image_either(server, made):
    del server.images[OLD]
    server.git["stale"] = True
    for extra in ([], [], ["--image", f"signalweave:{su.si.source_version(server)}"]):
        code, text = restore(server, made, *extra)
        assert code == 1 and ("another one than its name says" if extra else "version") in text and not server.services
        assert not (server.tmp / "s2").exists(), text


def newer(h, numbers, marker):
    """An image whose core stores events (its nodes erase them) and whose API never gets healthy."""
    h.images[NEW] = ("2" * 64, "new", False, lambda db: store(db, numbers, marker))


def test_a_failed_upgrade_to_a_newer_schema_goes_back_without_losing_a_confirmed_event(server):
    newer(server, range(5, 12), 99)
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and "7 events that were stored after it were added" in text and "runs signalweave:local" in text
    assert server.services["core"]["image"] == OLD and running(server)
    assert ids(server.volume / "core.db") == expected(*range(12))
    assert "SW_IMAGE" not in su.si.read_env(server.tmp / "signalweave.env")
    core = CoreService(str(server.volume / "core.db"))  # the older code opens it
    assert core.verify_audit() and core.verify_rollups()
    core.close()
    (aside,) = backups(server)[0].glob("replaced-*")
    assert {p.name for p in aside.iterdir()} == {"core.db", "core.log", "api.log", "lost-told.txt"}
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in aside.iterdir())
    assert sorted(p.name for p in server.volume.iterdir()) == ["auth.db", "core.db"]


def test_going_back_to_the_snapshot_keeps_the_longer_retention(server):
    """The core that is started then sweeps at once."""
    def act(db):
        core = CoreService(str(db), node_rate=0)
        core.set_retention({"standard": 365}, NOW, "ada")
        core.close()
        store(db, range(5, 12), 99)
    server.images[NEW] = ("2" * 64, "new", False, act)
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and "Retention: standard 365 days" in text and "Not carried over: other settings, zones" in text
    core = CoreService(str(server.volume / "core.db"))
    assert core.retention.days["standard"] == 365
    core.close()


def test_a_failed_upgrade_with_the_same_schema_keeps_the_database(server):
    newer(server, range(5, 12), None)
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and "Kept as it is: 12 events now, 5 in the snapshot" in text
    assert ids(server.volume / "core.db") == expected(*range(12)) and running(server)


def dashboard_changes(h):
    """Lost if the snapshot takes the place of the live files: one event is deleted, and bob replaces ada."""
    with closing(sqlite3.connect(h.volume / "core.db")) as db:
        db.execute("DELETE FROM events WHERE event_id=?", (event_of[1].event_id,))
        db.commit()
    accounts = AuthStore(str(h.volume / "auth.db"))
    accounts.set_user("bob", PW, "admin")
    accounts.delete_user("ada")


def names(h):
    with closing(sqlite3.connect(f"file:{h.volume / 'auth.db'}?mode=ro", uri=True)) as db:
        return {r[0] for r in db.execute("SELECT name FROM users")}


@pytest.mark.parametrize("answer", [(125, "Error: no"), (137, ""), (1, "Snapshot failed (OSError). Check x."),
                                    (1, "Snapshot failed (OperationalError). Check x.")])
def test_a_check_that_failed_once_does_not_replace_the_database(server, answer):
    cli(server, "upgrade", "--image", NEW)
    dashboard_changes(server)
    server.fail["recover /data/core.db"], server.fail["recover /data/auth.db"] = times(1, answer), times(1, answer)
    code, text = cli(server, "rollback", backups(server)[0])
    assert code == 0 and server.services["core"]["image"] == OLD, text
    assert ids(server.volume / "core.db") == expected(0, 2, 3, 4) and names(server) == {"bob"}


@pytest.mark.parametrize("answer", [(125, "Error: no"), None, (1, "Snapshot failed (OSError). Check x.")])
def test_a_check_that_cannot_be_made_leaves_the_database_alone(server, answer):
    newer(server, range(5, 12), None)
    if answer is None:  # no answer in time: not asked again, it can take an hour
        run = server.run
        server.run = lambda cmd, *a, **k: (server.argv.append(cmd) if f"/check-{su.CORE}" in " ".join(cmd)
                                           else run(cmd, *a, **k))
    else:
        server.fail[f"/check-{su.CORE}"] = lambda _: answer
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 3 and "could not be checked" in text and "was not changed" in text
    assert f"rollback {backups(server)[0]}" in text and ids(server.volume / "core.db") == expected(*range(12))
    if answer is None:
        assert sum(f"/check-{su.CORE}" in " ".join(a) for a in server.argv) == 1
        del server.run
    server.fail.clear()
    server.clock += 5
    assert cli(server, "rollback", backups(server)[0])[0] == 0  # the advice in that message works
    assert ids(server.volume / "core.db") == expected(*range(12)) and running(server)


def test_a_damaged_database_is_replaced_and_what_can_be_read_is_carried_over(server):
    cli(server, "upgrade", "--image", NEW)
    (server.volume / "auth.db").write_bytes(b"not a database" * 100)
    code, text = cli(server, "rollback", backups(server)[0])
    assert code == 0 and "The accounts are those of the snapshot" in text and names(server) == {"ada"}


@pytest.mark.parametrize("later", ["works", "fails"])
def test_a_journal_with_a_damaged_end_does_not_cost_the_settings(server, later):
    """The old version can use such a database. The journal is kept, because it is gone after the first start."""
    cli(server, "upgrade", "--image", NEW)
    text = "5 events, audit tail empty\nINCOMPLETE: the journal (-wal) is damaged: 1 transactions are missing\n"
    server.fail["recover /data/core.db"] = lambda _: (1, text)
    dashboard_changes(server)
    if later == "fails":
        server.fail["recover /data/auth.db"] = lambda _: (125, "Error: no")
    code, text = cli(server, "rollback", backups(server)[0])
    assert code == (later == "fails") and "INCOMPLETE: the journal" in text
    assert ids(server.volume / "core.db") == expected(0, 2, 3, 4)
    (aside,) = backups(server)[0].glob("replaced-*")
    assert ids(aside / "core.db") == expected(0, 2, 3, 4)


FULL = (1, "OSError: [Errno 28] No space left on device")


@pytest.mark.parametrize("what", ["/check-core.db", "/check-auth.db", "import os, shutil, sys\nname, to", " carry ",
                                  "who = pwd.getpwnam", "restore /backup/auth.db", "podman stop", "filter volume="])
def test_a_rollback_that_fails_before_it_changed_data_starts_the_running_version_again(server, what):
    cli(server, "upgrade", "--image", NEW)
    with closing(sqlite3.connect(server.volume / "core.db")) as db:  # so that the snapshot is needed
        db.execute("UPDATE settings SET value='99' WHERE key='schema_version'")
        db.commit()
    if "auth" in what:
        (server.volume / "auth.db").write_bytes(b"not a database" * 100)
    made, before, server.clock = backups(server)[0], tree(server.volume), server.clock + 5
    kept = tree(made)
    server.fail[what] = lambda _: (125, "Error: no") if "who" in what else FULL
    code, text = cli(server, "rollback", made)
    assert code == 1 and "The rollback was not done" in text and "NEEDS ATTENTION" not in text, text
    assert running(server) and server.services["core"]["image"] == NEW
    assert su.si.read_env(server.tmp / "signalweave.env")["SW_IMAGE"] == NEW
    assert {k: v[1] for k, v in tree(server.volume).items()} == {k: v[1] for k, v in before.items()}
    assert {k: v[1] for k, v in tree(made).items()} == {k: v[1] for k, v in kept.items()}


@pytest.mark.parametrize("why", ["full", "read-only"])
def test_a_rollback_without_room_is_refused_before_anything_stops(server, why, monkeypatch):
    cli(server, "upgrade", "--image", NEW)
    made = backups(server)[0]
    server.argv.clear()
    if why == "full":
        monkeypatch.setattr(server, "free_bytes", lambda _: 1000, raising=False)
    else:
        monkeypatch.setattr(su.os, "access", lambda *_: False)
    code, text = cli(server, "rollback", made)
    assert code == 1 and "Nothing was changed" in text and running(server) and "stop" not in verbs(server)
    assert not list(made.glob("replaced-*"))


def test_both_files_are_replaced_together_or_not_at_all(server):
    """Putting them in place is one step, and it is tried again if podman could not start it."""
    cli(server, "upgrade", "--image", NEW)
    for name in ("core.db", "auth.db"):
        (server.volume / name).write_bytes(b"not a database" * 100)
    server.fail["who = pwd.getpwnam"] = times(1)
    server.fail[" carry "] = lambda _: (0, "0 events carried over\n")
    code, text = cli(server, "rollback", backups(server)[0])
    assert code == 0 and ids(server.volume / "core.db") == expected(*range(5)) and names(server) == {"ada"}, text
    assert sum("who = pwd.getpwnam" in " ".join(a) for a in server.argv) == 2


def test_a_new_version_that_reports_another_version_is_not_accepted(server):
    server.fail["build_info"] = lambda h: (0, "version other\n") if h.services["api"]["image"] == NEW else None
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and "reports another version" in text and server.services["api"]["image"] == OLD


@pytest.mark.parametrize("action", ["upgrade", "rollback"])
def test_going_back_is_no_success_while_the_newer_image_still_runs(server, action):
    """podman-compose could not remove the newer containers, and started those again."""
    def keep(h):
        for c in h.services.values():
            c["running"] = True
        return 125, "Error: container is in use"
    if action == "rollback":
        assert cli(server, "upgrade", "--image", NEW)[0] == 0
        server.fail["podman-compose"] = keep
        code, text = cli(server, "rollback", backups(server)[0])
    else:
        server.fail["podman-compose"] = lambda h: keep(h) if h.services["core"]["image"] == NEW else None
        server.fail["build_info"] = lambda h: (0, "version other\n")
        code, text = cli(server, "upgrade", "--image", NEW)
    assert server.services["core"]["image"] == NEW and "did not replace the containers" in text
    if action == "rollback":  # the same containers on the same data: that is the server of before
        assert code == 1 and "the server runs as before" in text and image_in_use(server) == NEW, text
    else:
        assert code == 3 and f"upkeep.py rollback {backups(server)[0]}" in text
    assert "Rollback complete" not in text and f"the server runs {OLD}" not in text


@pytest.mark.parametrize("action", ["upgrade", "failed upgrade", "rollback"])
def test_a_signal_after_the_switch_does_not_say_that_nothing_changed(server, action, monkeypatch):
    say, pressed = su.Upkeep.say, []

    def press(*_):
        pressed.append(1)
        os.kill(os.getpid(), signal.SIGTERM)

    def saying(self, text):
        if re.search(r"complete\. The server runs|upgrade failed, and", text):
            press()
        say(self, text)
    if action == "rollback":
        cli(server, "upgrade", "--image", NEW)
    monkeypatch.setattr(su.Upkeep, "say", saying)
    if action == "upgrade":  # also while the image is asked for the version to print
        version = su.Upkeep.image_version
        monkeypatch.setattr(su.Upkeep, "image_version", lambda self, name: (
            press() if self.running_said else None, version(self, name))[1])
        monkeypatch.setattr(su.Upkeep, "running_said", False, raising=False)
        why = su.Upkeep.why_unhealthy

        def checked(self, image):
            result = why(self, image)
            self.running_said = True
            return result
        monkeypatch.setattr(su.Upkeep, "why_unhealthy", checked)
    elif action == "failed upgrade":
        newer(server, range(5, 7), None)
    before = [signal.getsignal(s) for s in su.SIGNALS]
    code, text = cli(server, *(("rollback", backups(server)[0]) if action == "rollback" else (
        "upgrade", "--image", NEW)))
    assert pressed and code == (action == "failed upgrade") and "as it was" not in text, text
    assert server.services["core"]["image"] == (NEW if action == "upgrade" else OLD)
    assert [signal.getsignal(s) for s in su.SIGNALS] == before


@pytest.mark.parametrize("answer, listed", [((1, "Refused: integrity check failed.\nTraceback: x"), False),
                                            ((1, "2026 deletion: all\nINCOMPLETE: a record cannot be read\n"), True)])
def test_a_list_of_changes_that_could_not_be_made_is_said(server, answer, listed):
    newer(server, range(5, 12), 99)
    server.fail["core_snapshot.py changes "] = lambda _: answer
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and "Traceback" not in text and ("2026 deletion" in text) == listed
    assert ("THE LIST COULD NOT BE MADE: Refused: integrity check failed" in text) != listed


def test_an_interrupted_upgrade_goes_back(server):
    def stop(h):
        h.fail.clear()
        raise KeyboardInterrupt
    server.fail["podman-compose"] = stop
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and "it was interrupted" in text and server.services["core"]["image"] == OLD and running(server)


def test_going_back_that_fails_says_what_a_person_needs(server):
    newer(server, range(5, 12), 99)
    server.fail[" carry "] = lambda _: (1, "Snapshot failed (OSError). Check\nTraceback: secret-looking")
    code, text = cli(server, "upgrade", "--image", NEW)
    (aside,) = backups(server)[0].glob("replaced-*")
    assert code == 3 and "NEEDS ATTENTION" in text and str(aside) in text and "secret-looking" not in text
    assert ids(aside / "core.db") == expected(*range(12)) == ids(server.volume / "core.db")


def test_an_upgrade_of_an_unhealthy_server_or_to_a_missing_image_is_refused(server):
    code, text = cli(server, "upgrade", "--image", "signalweave:nowhere")
    assert code == 1 and "not on this machine" in text
    server.images[OLD] = (*server.images[OLD][:2], False, None)
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and "not both running and healthy" in text and backups(server) == []


def test_the_image_that_ran_gets_a_name_if_its_tag_was_moved(server):
    server.images["running"] = server.images[OLD]
    server.images[OLD] = ("4" * 64, "rebuilt, never started", True, None)
    server.services = {s: {"running": True, "image": "running"} for s in ("core", "api")}
    server.images[NEW] = ("2" * 64, "new", False, None)
    del server.images[OLD]
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and "signalweave:kept-" + "1" * 12 in text
    assert server.images[server.services["core"]["image"]][0] == "1" * 64


def test_rollback_by_hand_after_a_good_upgrade(server):
    cli(server, "upgrade", "--image", NEW)
    store(server.volume / "core.db", range(5, 9))
    made = backups(server)[0]
    code, text = cli(server, "rollback", made)
    assert code == 0 and server.services["api"]["image"] == OLD and "9 events now" in text
    assert ids(server.volume / "core.db") == expected(*range(9))
    code, text = cli(server, "rollback", made)
    assert code == 1 and "already runs" in text


@pytest.mark.parametrize("answer, said", [
    ((0, "2\n"), "THE SECOND STEP AT SIGN-IN IS OFF while signalweave:local runs"), ((0, "0\n"), None),
    ((1, "disk I/O error"), "could not be checked"), (None, None)])
def test_going_back_to_a_version_without_the_second_step_says_so(server, answer, said):
    """What is asked of the old image is tried with the released version in tests/test_second_step.py."""
    cli(server, "upgrade", "--image", NEW)
    if answer:
        server.fail["signalweave_api.secondstep"] = lambda _: answer
    code, text = cli(server, "rollback", backups(server)[0])
    assert code == 0 and running(server), text
    assert said in text if said else "SECOND STEP" not in text and "could not be checked" not in text
    if answer == (0, "2\n"):
        assert "Accounts that have one: 2." in text and text.index("SECOND STEP") < text.index("start that version")


@pytest.mark.parametrize("answer, said", [
    ((0, "3\n"), "some places: 3. THEY CANNOT SIGN IN while signalweave:local runs"), ((0, "0\n"), None),
    ((1, "disk I/O error"), "some places could not be checked"), (None, None)])
def test_going_back_to_a_version_without_limits_says_so(server, answer, said):
    """What is asked of the old image is tried with older versions in tests/test_place_limits.py."""
    cli(server, "upgrade", "--image", NEW)
    if answer:
        server.fail["signalweave_api.places"] = lambda _: answer
    code, text = cli(server, "rollback", backups(server)[0])
    assert code == 0 and running(server), text
    assert said in text if said else "some places" not in text


@pytest.mark.parametrize("answer, said", [
    ((0, "2\n"), "a password of their own: 2. While signalweave:local runs"), ((0, "0\n"), None),
    ((1, "disk I/O error"), "has to be replaced could not be checked"), (None, None)])
def test_going_back_to_a_version_without_given_passwords_says_so(server, answer, said):
    cli(server, "upgrade", "--image", NEW)
    if answer:
        server.fail["signalweave_api.accounts"] = lambda _: answer
    code, text = cli(server, "rollback", backups(server)[0])
    assert code == 0 and running(server), text
    assert said in text if said else "an admin gave" not in text


def test_what_is_asked_about_given_passwords_counts_those_still_to_be_replaced(tmp_path):
    file = tmp_path / "auth.db"
    store = AuthStore(str(file))
    for name in ("ada", "vic"):
        store.set_user(name, PW, "viewer")

    def asked(known, limits=True):
        script = su.GIVEN_LOST.replace("/data/auth.db", str(file))
        if not known:  # as in an image without the module
            script = script.replace('"signalweave_api.accounts"', '"signalweave_api.not_there"')
        if not limits:
            script = script.replace('"signalweave_api.places"', '"signalweave_api.not_there"')
        env = {**os.environ, "PYTHONPATH": str(ROOT / "apps/api")}
        return subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env,
                              check=True).stdout.strip()
    assert asked(False) == "0"
    with closing(sqlite3.connect(file)) as db, db:
        db.execute("INSERT INTO given_passwords SELECT name, salt FROM users WHERE name='vic'")
        db.execute("INSERT INTO given_passwords VALUES ('ada', x'00')")  # of a password that was replaced
    assert asked(False) == "1" and asked(True) == "0"
    with closing(sqlite3.connect(file)) as db, db:
        db.execute("INSERT INTO limited SELECT name, salt FROM users WHERE name='vic'")
    assert asked(False) == "1" and asked(False, limits=False) == "0", "there vic cannot sign in at all"
    with closing(sqlite3.connect(file)) as db, db:
        db.execute("DROP TABLE given_passwords")  # a file of a version before them
    assert asked(False) == "0"


# ------------------------------------------------------------------------------------------------ restore

def restore(h, made, *extra, project="second"):
    return cli(h, "restore", made, "--project", project, "--secrets", h.tmp / "s2", *extra, env="new.env")


@pytest.fixture
def made(server):
    assert cli(server, "backup")[0] == 0
    server.old_volume, server.services = server.volume, {}
    return backups(server)[0]


def test_a_restore_gives_a_new_project_the_same_data_and_secrets(server, made):
    code, text = restore(server, made, "--api-port", "9443")
    assert code == 0 and running(server) and server.volume != server.old_volume, text
    assert ids(server.volume / "core.db") == expected(*range(5))
    assert AuthStore(str(server.volume / "auth.db")).login("ada", PW, "::1")
    modes = [{str(p.relative_to(d)): (p.stat().st_mode, p.read_bytes() if p.is_file() else b"") for p in d.rglob("*")}
             for d in (server.tmp / "secrets", server.tmp / "s2")]
    assert modes[0] == modes[1] and stat.S_IMODE((server.tmp / "s2").stat().st_mode) == 0o700
    env = su.si.read_env(server.tmp / "new.env")
    assert env["SW_SECRETS"] == str(server.tmp / "s2") and env["SW_API_PORT"] == "9443" and env["SW_IMAGE"] == OLD
    core = CoreService(str(server.volume / "core.db"))
    assert core.verify_audit()
    core.close()


@pytest.mark.parametrize("chosen", [False, True])
def test_an_address_given_to_a_restore_is_a_choice_that_a_reissue_keeps(server, chosen):
    si, new = su.si, server.tmp / "new.env"
    with (server.tmp / "signalweave.env").open("a") as f:
        f.write("SW_MQTT_BIND=192.168.1.50\nSW_API_BIND=192.168.1.50\n" + "SW_BIND_CHOSEN=192.168.1.50\n" * chosen)
    assert cli(server, "backup")[0] == 0
    server.old_volume, server.services = server.volume, {}
    code, text = restore(server, backups(server)[0], "--bind", "10.0.0.5")
    env = si.read_env(new)
    assert code == 0 and {env[k] for k in ("SW_MQTT_BIND", "SW_API_BIND", "SW_BIND_CHOSEN")} == {"10.0.0.5"}, text

    class Here(si.Host):
        def lan_address(self):
            return "192.168.1.99"

        def own_address(self, addr):
            return addr in ("192.168.1.99", "10.0.0.5")
    for reissue in (False, True):
        cfg = si.Config(secrets_dir=server.tmp / "s2", env_file=new, hosts=["10.0.0.5"], reissue=reissue)
        assert si.listen_on(Here(), cfg).address == "10.0.0.5"


def test_a_restore_without_an_address_keeps_the_one_that_was_chosen_while_it_is_here(server):
    with (server.tmp / "signalweave.env").open("a") as f:
        f.write("SW_MQTT_BIND=10.0.0.5\nSW_API_BIND=10.0.0.5\nSW_BIND_CHOSEN=10.0.0.5\n")
    assert cli(server, "backup")[0] == 0
    server.old_volume, server.services = server.volume, {}
    assert restore(server, backups(server)[0])[0] == 0
    cfg = su.si.Config(secrets_dir=server.tmp / "s2", env_file=server.tmp / "new.env", reissue=True)
    host = su.si.Host()
    host.lan_address = lambda: "192.168.1.99"
    for here, wanted in ((True, "10.0.0.5"), (False, "192.168.1.99")):
        host.own_address = lambda addr, here=here: here
        assert su.si.listen_on(host, cfg).address == wanted


def test_nothing_here_runs_beside_an_init(server, made):
    before, new = tree(server.tmp), ["--project", "second", "--secrets", server.tmp / "s2"]
    for path, args, env in (
            (server.tmp / "signalweave.env", ["backup"], "signalweave.env"),
            (server.tmp / "secrets", ["upgrade", "--image", NEW], "signalweave.env"),
            (server.tmp / "secrets", ["rollback", made], "signalweave.env"),
            (server.tmp / "new.env", ["restore", made, *new], "new.env"),
            (server.tmp / "s2", ["restore", made, *new], "new.env")):
        with su.si.alone(path):  # as an init has it
            code, text = cli(server, *args, env=env)
        assert code == 1 and su.init_secrets.BUSY in text, text
    assert tree(server.tmp) == before


@pytest.mark.parametrize("secrets,env", [("s2", "s2/new.env"), ("s2", "s2/a/b/new.env"), ("a/b/s2", "a/b/s2/new.env"),
                                         ("a/b/s2", "a/new.env"), ("a/s2", "b/new.env"), ("a/s2", "a/s2.env")])
def test_a_restore_into_folders_that_are_not_there_yet(server, made, secrets, env):
    args = ["restore", made, "--project", "second", "--secrets", server.tmp / secrets]
    before = tree(server.tmp)
    assert cli(server, *args, "--dry-run", env=env)[0] == 0 and tree(server.tmp) == before
    with su.si.alone(server.tmp / secrets):
        assert cli(server, *args, env=env)[0] == 1 and tree(server.tmp) == before
    code, text = cli(server, *args, "--api-port", 1, env=env)  # a port in use
    assert code == 1 and "127.0.0.1:1 cannot be used" in text and tree(server.tmp) == before, text
    code, text = cli(server, *args, env=env)
    assert code == 0 and "Restore complete" in text, text
    assert su.si.read_env(server.tmp / env)["SW_SECRETS"] == str(server.tmp / secrets)
    assert (server.tmp / secrets / "ca.crt").exists()
    after = tree(server.tmp)
    code, text = cli(server, *args, env=env)  # what is there is still never written over
    assert code == 1 and tree(server.tmp) == after


def test_a_restore_needs_two_paths_that_a_settings_file_can_have(server, made):
    before = tree(server.tmp)
    for secrets, said in (("new.env", "the same path"), ("a #b", "cannot be written"), ("a\nb", "cannot be written")):
        args = ["restore", made, "--project", "second", "--secrets", server.tmp / secrets]
        code, text = cli(server, *args, env="new.env")
        assert code == 1 and said in text and tree(server.tmp) == before, text


def odd_backup(server, text):
    """A backup as a version made it that did not look at how the settings file is written."""
    env = server.tmp / "signalweave.env"
    env.write_text(env.read_text() + text)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(su.si, "odd_lines", lambda text: [])
        assert cli(server, "backup")[0] == 0
    server.old_volume, server.services = server.volume, {}
    return backups(server)[0]


BOTH = "SW_API_BIND=10.0.0.5\nSW_MQTT_BIND=10.0.0.5\n"


@pytest.mark.parametrize("lines,flags,kept,said,unsaid", [
    # what the restore sets itself does not come back through a line of the backup
    (BOTH + "SW_API_BIND = 0.0.0.0\n", ["--bind", "127.0.0.1"], [], [], ["ATTENTION"]),
    ("export SW_IMAGE=x\nSW_API_PORT='1'\nSW_SECRETS =/x\n", ["--api-port", "9443"], [], [], ["ATTENTION"]),
    # nor does one that a plain line below it had replaced
    ("SW_API_BIND = 0.0.0.0\n" + BOTH, [], [], [], ["ATTENTION"]),
    # the others stay, and it is said what they do
    (BOTH + "SW_API_BIND = 0.0.0.0\n", [], ["SW_API_BIND = 0.0.0.0"],
     ["Line {n} of the settings file is not", "an upgrade and a rollback stop, and a backup warns",
      "the dashboard will listen on 0.0.0.0, which is not a private address, when somebody starts"], ["the broker "]),
    ("SW_MQTT_BIND=${ADDR}\n", [], ["SW_MQTT_BIND=${ADDR}"], ["where the broker listens when somebody"],
     ["the dashboard "]),
    ("SW_NODE_RATE = 80 # x\n", [], ["SW_NODE_RATE = 80 # x"], ["Line {n} of"], ["listen on", "listens"]),
    ("TZ='a\nexport SW_NODE_RATE=80\nSW_HOSTNAME=x\n", [], ["export SW_NODE_RATE=80", "TZ='a"], ["Lines {n}, {m} of"],
     ["listen on"]),
    # and so with a public address that is written plainly
    ("SW_API_BIND=0.0.0.0\n", [], [], ["the dashboard listens on 0.0.0.0, which is not a private address"],
     ["the broker ", "not written plainly", "will listen"]),
    (BOTH, ["--bind", "8.8.4.4"], [], ["the dashboard listens on 8.8.4.4", "the broker listens on 8.8.4.4"], []),
    (BOTH, [], [], [], ["ATTENTION"])])
def test_a_restore_writes_a_clean_settings_file_and_says_what_is_not(server, lines, flags, kept, said, unsaid):
    code, text = restore(server, odd_backup(server, lines), *flags)
    new = (server.tmp / "new.env").read_text().splitlines()
    odd = [n for n, line in enumerate(new, 1) if su.si.odd_lines("\n".join(new[:n]))[-1:] and line in kept]
    assert code == 0 and new[len(new) - len(kept):] == kept and len(odd) == len(kept), text
    assert not su.si.odd_lines("\n".join(new[:len(new) - len(kept)]))
    at = dict(zip("nm", odd, strict=False))
    assert all(s.format(**at) in text for s in said) and not any(s in text for s in unsaid), text
    if "--bind" in flags:
        assert su.si.by_compose("\n".join(new))["SW_API_BIND"] == flags[1]


def test_a_restore_moves_the_path_in_a_line_that_is_not_plain_too(server):
    """As compose read it on the old server, the key came from the secrets directory."""
    code, text = restore(server, odd_backup(server, f"SW_COMMAND_KEY ={server.tmp}/secrets/commands/porch.key\n"))
    assert code == 0 and f"SW_COMMAND_KEY ={server.tmp}/s2/commands/porch.key\n" in (server.tmp / "new.env").read_text()


def test_a_settings_file_that_lies_with_the_secrets_is_in_the_backup(server):
    inside = server.tmp / "secrets" / "own.env"
    inside.write_bytes((server.tmp / "signalweave.env").read_bytes())
    code, text = cli(server, "backup", env="secrets/own.env")
    assert code == 0, text
    assert (backups(server)[0] / "secrets" / "own.env").exists()


def test_a_restore_without_an_address_chooses_none(server, made):
    assert restore(server, made)[0] == 0 and "SW_BIND_CHOSEN" not in su.si.read_env(server.tmp / "new.env")


def test_a_file_deep_in_the_secrets_directory_is_restored(server):
    deep = server.tmp / "secrets" / "custom" / "tls" / "more" / "site.conf"
    deep.parent.mkdir(parents=True)
    deep.write_text("x")
    assert cli(server, "backup")[0] == 0
    made = backups(server)[0]
    assert {stat.S_IMODE(p.stat().st_mode) for p in made.rglob("*") if p.is_dir()} == {0o700}
    server.services = {}
    code, text = restore(server, made)
    assert code == 0, text
    (back,) = [p for p in server.tmp.rglob("site.conf") if made not in p.parents and p != deep]
    assert back.read_text() == "x" and {stat.S_IMODE(p.stat().st_mode) for p in list(back.parents)[:3]} == {0o755}


def test_a_restore_never_writes_over_anything(server, made):
    for thing in ("s2", "new.env"):
        (server.tmp / thing).mkdir()
        code, text = restore(server, made)
        assert code == 1 and "exists already" in text
        (server.tmp / thing).rmdir()
    code, text = restore(server, made, project="signalweave")
    assert code == 1 and "never writes over" in text
    code, text = restore(server, made, "--api-port", "1")
    assert code == 1 and "cannot be used" in text and not (server.tmp / "s2").exists()


@pytest.mark.parametrize("damage", ["change", "remove", "manifest", "outside"])
def test_a_damaged_backup_is_refused(server, made, damage):
    if damage == "change":
        with (made / "core.db").open("ab") as f:
            f.write(b"x")
    elif damage == "remove":
        (made / "secrets/ca.key").unlink()
    elif damage == "manifest":
        (made / "backup.json").unlink()
    else:
        doc = json.loads((made / "backup.json").read_text())
        doc["files"]["secrets/../../x"] = {"sha256": "0", "mode": 0o600}
        (made / "backup.json").write_text(json.dumps(doc))
    code, text = restore(server, made)
    assert code == 1 and "backup" in text and not (server.tmp / "s2").exists() and len(server.volumes) == 1


def test_a_failed_restore_removes_only_what_it_made(server, made):
    before = tree(server.old_volume)
    server.fail["verify /data/auth.db"] = lambda _: (1, "Refused: not a complete accounts database.")
    code, text = restore(server, made)
    assert code == 1 and "was removed again" in text
    assert server.volumes == {"signalweave_core-data"} and tree(server.old_volume) == before
    assert not (server.tmp / "s2").exists() and not (server.tmp / "new.env").exists()


def test_a_lost_race_for_the_settings_file_leaves_the_file_of_the_other_process(server, made, monkeypatch):
    env, put = server.tmp / "new.env", su.Upkeep.put_secrets

    def race(*args):  # after the check that the file does not exist
        put(*args)
        env.write_text("of another restore\n")
    monkeypatch.setattr(su.Upkeep, "put_secrets", race)
    code, text = restore(server, made)
    assert code == 1 and "FileExistsError" in text and env.read_text() == "of another restore\n"
    assert not (server.tmp / "s2").exists() and server.volumes == {"signalweave_core-data"}


def test_a_new_file_that_cannot_be_written_to_its_end_is_removed_and_an_existing_one_is_not(tmp_path, monkeypatch):
    def full(_):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(su.os, "fsync", full)
    path = tmp_path / "x"
    with pytest.raises(OSError):
        su.write_new(path, b"1")
    assert not path.exists()
    path.write_bytes(b"other")
    with pytest.raises(FileExistsError):
        su.write_new(path, b"1")
    assert path.read_bytes() == b"other"


@pytest.mark.parametrize("answer", [(125, "Error: no"), (0, "")])
def test_a_restore_without_a_start_says_when_the_containers_were_not_made(server, made, answer):
    """Older versions of podman-compose do not report it, so the containers are looked for too."""
    server.fail["podman-compose"] = lambda _: answer
    code, text = restore(server, made, "--no-start")
    assert code == 3 and "containers could not be made" in text and "Restore complete" not in text
    assert ids(server.volume / "core.db") == expected(*range(5)) and "up -d" in text
    assert (server.tmp / "new.env").exists()


def test_a_restore_without_a_start_makes_the_containers(server, made):
    code, text = restore(server, made, "--no-start")
    assert code == 0 and "not started" in text and not running(server)
    assert set(server.services) == {"mqtt", "core", "api"}


def test_a_restore_that_runs_another_image_is_not_complete(server, made):
    server.fail["podman-compose"] = lambda h: (h.begin(NEW), (0, ""))[1]
    code, text = restore(server, made)
    assert code == 3 and f"do not run {OLD}" in text and "Restore complete" not in text


@pytest.mark.parametrize("step", ["podman-compose", "podman inspect"])
@pytest.mark.parametrize("extra", [[], ["--no-start"]])
def test_an_interrupted_restore_says_what_is_there_and_what_to_do_with_it(server, made, step, extra):
    if extra and step == "podman inspect":
        pytest.skip("there is no wait without a start")

    def press(h):
        h.fail.clear()
        os.kill(os.getpid(), signal.SIGINT)
    server.fail[step] = press
    code, text = restore(server, made, *extra)
    assert code == 3 and "as it was" not in text and "Interrupted" in text
    for thing in ("second_core-data", str(server.tmp / "s2"), str(server.tmp / "new.env"), "up -d", "down -v"):
        assert thing in text
    assert ids(server.volume / "core.db") == expected(*range(5))


@pytest.mark.parametrize("step", ["volume create", "restore /backup/core.db"])
def test_a_restore_interrupted_before_the_data_is_in_place_leaves_nothing(server, made, step):
    def press(h):
        h.fail.clear()
        os.kill(os.getpid(), signal.SIGTERM)
    server.fail[step] = press
    code, text = restore(server, made)
    assert code == 1 and "Interrupted. Nothing of this restore is left" in text
    assert server.volumes == {"signalweave_core-data"}
    assert not (server.tmp / "s2").exists() and not (server.tmp / "new.env").exists()


def test_a_volume_that_cannot_be_removed_again_is_named(server, made):
    server.fail["verify /data/auth.db"] = server.fail["volume rm"] = lambda _: (1, "Refused: x.")
    code, text = restore(server, made)
    assert code == 3 and "Refused: x." in text and "could not be removed" in text and "second_core-data" in text


# ------------------------------------------------------------------------------ a signal at every step

class Quick(Podman):
    """The same podman, with the answers of the snapshot tool made up, that presses Ctrl-C at the step `at`: before
    or after a command, when a line is written, or while it sleeps."""
    at, step, pressed, refuses, data = 0, 0, False, False, 0
    stored = 0  # events since the snapshot

    def tick(self):
        self.step += 1
        if self.step == self.at:
            self.pressed = True
            os.kill(os.getpid(), signal.SIGTERM)

    def run(self, cmd, *args, **kw):
        self.tick()
        got = super().run(cmd, *args, **kw)
        self.tick()
        return got

    def sleep(self, s):
        self.tick()
        super().sleep(s)

    def write(self, text):
        self.tick()
        self.text += text
        return len(text)

    def flush(self):
        pass

    def box(self, cmd):
        line = " ".join(cmd)
        if su.PROBE in cmd:
            return 0, json.dumps({"tool": True, "schema": 1, "core": 1, "all": 1})
        assert not any(self.services.get(s, {}).get("running") for s in su.USING) or "/data" not in line
        if su.FILES in cmd:
            return 0, f"core.db {self.data}\n"
        if su.PUT_IN_PLACE in cmd:  # the snapshot is of the old version, which can use it
            self.data, self.refuses = self.data + 1, False
        if " recover " in line and "/check-" in line and self.refuses:
            return 1, "Refused: a newer version of SignalWeave wrote this database."
        if " recover " in line and "/check-" not in line:
            path = Path(next(c for c in cmd if ":/backup:" in c).split(":")[0]) / (
                "auth.db" if "--accounts" in cmd else "core.db")
            path.write_bytes(b"copy")
            path.chmod(0o600)
        if " recover /data/core.db /backup/core.db" in line and self.stored:
            return 0, f"{5 + self.stored} events, audit tail abd\n"
        if " carry " in line:
            return 0, "2 events carried over\n"
        return 0, "1 accounts, 1 admin\n" if "--accounts" in cmd else "5 events, audit tail abc\n"


@pytest.fixture(scope="module")
def ready(tmp_path_factory):
    d = tmp_path_factory.mktemp("ready")
    su.init_secrets.init(d / "secrets", ["porch"], ["192.168.1.50"])
    return d


def quick(tmp, ready, at, full):
    tmp.mkdir()
    shutil.copytree(ready / "secrets", tmp / "secrets")
    h = Quick(tmp)
    h.text = ""
    h.volume.mkdir()
    h.volumes.add("signalweave_core-data")
    (tmp / "signalweave.env").write_text(f"SW_SECRETS={tmp / 'secrets'}\n")
    h.begin(OLD, full)
    return h


def do(h, *args, env="signalweave.env"):
    h.step, h.text = 0, ""
    code = su.main([*map(str, args), "--env-file", str(h.tmp / env), "--wait", "20"], host=h, out=h)
    return code, h.text


def every_step(tmp_path, ready, full, prepare, args, env="signalweave.env"):
    """(host, exit status, output) with a signal at each step in turn, until the command ends before the step."""
    for at in range(1, 1000):
        h = quick(tmp_path / f"run {at}", ready, 0, full)
        prepare(h)
        h.at = at
        code, text = do(h, *args(h), env=env)
        if not h.pressed:
            assert at > 40, "the steps are not counted"
            return
        yield h, code, text
        shutil.rmtree(h.tmp)
    raise AssertionError("it never ends")


def image_in_use(h):
    """The one image that core, the dashboard and the edge run, which has to be the one in the settings file."""
    (image,) = {c["image"] for s, c in h.services.items() if s != "mqtt"}
    assert running(h) and su.si.image_of(su.si.read_env(h.tmp / "signalweave.env")) == image
    return image


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("fails", [None, "version", "health", "schema"])
def test_a_signal_at_any_step_of_an_upgrade(tmp_path, ready, fails, full):
    if full and fails == "health":
        pytest.skip("as without an edge")

    def prepare(h):
        h.refuses = fails == "schema"
        if fails in ("version", "schema"):
            h.fail["build_info"] = lambda h: (0, "version other\n") if h.services["api"]["image"] == NEW else None
        elif fails:
            h.images[NEW] = (*h.images[NEW][:2], False, None)
    ends = set()
    for h, code, text in every_step(tmp_path, ready, full, prepare, lambda h: (
            "upgrade", "--image", NEW, "--to", h.tmp / "backups")):
        assert ("edge" in h.services) == full and set(h.services) >= {"mqtt", "core", "api"}
        kept = [(b / "backup.json").exists() for b in backups(h)]
        if "Upgrade complete" in text:
            assert (code, image_in_use(h), kept) == (0, NEW, [True]), text
        elif "The server is as it was." in text:
            assert (code, image_in_use(h), kept) == (1, OLD, []), text
            assert "Going back" not in text
        else:
            assert (code, image_in_use(h), kept) == (1, OLD, [True]) and f"the server runs {OLD} again" in text, text
        ends.add(text.strip().splitlines()[-1][:20])
    assert len(ends) == (2 if fails else 3)


@pytest.mark.parametrize("refuses", [False, True])
def test_a_signal_at_any_step_of_a_rollback(tmp_path, ready, refuses):
    def prepare(h):
        assert do(h, "upgrade", "--image", NEW, "--to", h.tmp / "backups")[0] == 0
        h.clock, h.refuses = h.clock + 5, refuses
    codes = []
    for h, code, text in every_step(tmp_path, ready, True, prepare, lambda h: ("rollback", backups(h)[0])):
        codes.append(code)
        assert "edge" in h.services
        if code:
            assert code == 1 and "The server is as it was." in text and image_in_use(h) == NEW, text
        else:
            assert "Rollback complete" in text and image_in_use(h) == OLD, text
    assert codes == sorted(codes, reverse=True) and set(codes) == {0, 1}


def test_a_signal_at_any_step_of_a_backup(tmp_path, ready):
    codes = []
    for h, code, text in every_step(tmp_path, ready, True, lambda h: None, lambda h: (
            "backup", "--to", h.tmp / "backups")):
        codes.append(code)
        assert image_in_use(h) == OLD
        assert (code, [(b / "backup.json").exists() for b in backups(h)]) in ((0, [True]), (1, [])), text
        assert ("Backup complete" in text) == (code == 0) and ("The server is as it was." in text) == (code == 1)
    assert set(codes) == {0, 1}


@pytest.mark.parametrize("extra", [[], ["--no-start"]])
def test_a_signal_at_any_step_of_a_restore(tmp_path, ready, extra):
    def prepare(h):
        assert do(h, "backup", "--to", h.tmp / "backups")[0] == 0
        h.services = {}
    codes = []
    for h, code, text in every_step(tmp_path, ready, True, prepare, lambda h: (
            "restore", backups(h)[0], "--project", "second", "--secrets", h.tmp / "s2", *extra), env="new.env"):
        codes.append(code)
        there = [(h.tmp / "s2").exists(), (h.tmp / "new.env").exists(), "second_core-data" in h.volumes]
        if code == 1:
            assert "Nothing of this restore is left" in text and not any(there) and not h.services, text
        else:
            assert all(there) and ("Restore complete" in text) == (code == 0), text
            assert code == 0 or "Interrupted" in text and "down -v" in text
        if code == 0:
            assert running(h) == (not extra) and set(h.services) == {"mqtt", "core", "api", "edge"}
    assert codes[0] == 1 and codes[-1] == 0 and set(codes) == {0, 1, 3}


class Disk:
    """A disk that refuses the write number `at`, or that one and all after it. Removing always works."""

    def __init__(self, mp, at, stays_full):
        self.at, self.stays_full, self.writes, self.failed, self.off = at, stays_full, 0, False, False
        for module, name in ((os, "open"), (os, "mkdir"), (os, "fsync"), (os, "replace"), (os, "chmod"),
                             (io, "open"), (su.init_secrets.tempfile, "mkstemp")):
            mp.setattr(module, name, self.wrap(name, getattr(module, name)))

    def wrap(self, name, real):
        def call(*args, **kw):
            how = args[1] if name == "open" and len(args) > 1 else ""
            reads = name == "open" and not (how & os.O_CREAT if isinstance(how, int) else set(how) & set("wax+"))
            reads = reads or name == "mkdir" and os.path.isdir(args[0])
            if not self.off and not reads:
                self.writes += 1
                if self.writes == self.at or self.stays_full and self.writes > self.at:
                    self.failed = True
                    raise OSError(28, "No space left on device")
            return real(*args, **kw)
        return call


def every_write(tmp_path, ready, monkeypatch, stays_full, prepare, args, env="signalweave.env"):
    """(host, exit status, output) with each write of this command to the disk refused in turn."""
    for at in range(1, 300):
        h = quick(tmp_path / f"run {at}", ready, 0, True)
        prepare(h)
        given = args(h)
        with monkeypatch.context() as mp:
            disk = Disk(mp, at, stays_full)
            real = h.run

            def run(*a, disk=disk, real=real, **kw):  # what podman and its containers write is not the subject here
                disk.off = True
                try:
                    return real(*a, **kw)
                finally:
                    disk.off = False
            h.run = run
            code, text = do(h, *given, env=env)
        if not disk.failed:
            assert at > 5, "the writes are not counted"
            return
        assert "Traceback" not in text
        yield h, code, text
        shutil.rmtree(h.tmp)
    raise AssertionError("it never ends")


stays_full = pytest.mark.parametrize("stays_full", [False, True])


@stays_full
def test_a_refused_write_at_any_step_of_a_backup(tmp_path, ready, monkeypatch, stays_full):
    for h, code, text in every_write(tmp_path, ready, monkeypatch, stays_full, lambda h: None, lambda h: (
            "backup", "--to", h.tmp / "backups")):
        assert (code, image_in_use(h), backups(h)) == (1, OLD, []) and "No space left" in text, text


@stays_full
@pytest.mark.parametrize("sick", [False, True])
def test_a_refused_write_at_any_step_of_an_upgrade(tmp_path, ready, monkeypatch, stays_full, sick):
    def prepare(h):
        if sick:
            h.images[NEW] = (*h.images[NEW][:2], False, None)
    codes = set()
    for h, code, text in every_write(tmp_path, ready, monkeypatch, stays_full, prepare, lambda h: (
            "upgrade", "--image", NEW, "--to", h.tmp / "backups")):
        codes.add(code)
        if code == 3:  # the new version ran and may have stored events, and the way back needs the disk
            assert sick and "The new version is not in order" in text and "NEEDS ATTENTION" in text, text
            back = h.services["core"]["image"] == OLD and well(h) and (
                "signalweave.env: OSError (No space left on device). The server was started" in text)
            assert h.started > 1 and ("upkeep.py rollback" in text or back), text
        else:
            assert image_in_use(h) == (OLD if code else NEW) and ("Upgrade complete" in text) == (code == 0), text
            assert code == 1 or "disk did not confirm" in text
    assert codes == ({1, 3} if sick else {0, 1})


@stays_full
@pytest.mark.parametrize("refuses", [False, True])
def test_a_refused_write_at_any_step_of_a_rollback(tmp_path, ready, monkeypatch, stays_full, refuses):
    def prepare(h):
        assert do(h, "upgrade", "--image", NEW, "--to", h.tmp / "backups")[0] == 0
        h.clock, h.refuses = h.clock + 5, refuses
    codes = set()
    for h, code, text in every_write(tmp_path, ready, monkeypatch, stays_full, prepare, lambda h: (
            "rollback", backups(h)[0])):
        codes.add(code)
        if code == 3:  # only once the snapshot is in place, which the newer version does not have to accept
            assert refuses and "The snapshot is in place" in text and "NEEDS ATTENTION" in text, text
        elif code == 1:
            assert image_in_use(h) == NEW and "the server runs as before" in text and "No space left" in text, text
        else:
            assert image_in_use(h) == OLD and "Rollback complete" in text, text
    assert codes == ({0, 1, 3} if refuses else {0, 1})


@stays_full
def test_a_refused_write_at_any_step_of_a_restore(tmp_path, ready, monkeypatch, stays_full):
    def prepare(h):
        assert do(h, "backup", "--to", h.tmp / "backups")[0] == 0
        h.services = {}
    for h, code, text in every_write(tmp_path, ready, monkeypatch, stays_full, prepare, lambda h: (
            "restore", backups(h)[0], "--project", "second", "--secrets", h.tmp / "s2"), env="new.env"):
        assert code == 1 and "No space left" in text and not h.services, text
        assert not (h.tmp / "s2").exists() and not (h.tmp / "new.env").exists()
        assert "second_core-data" not in h.volumes


def test_an_owner_that_cannot_be_set_has_changed_no_data(server):
    cli(server, "upgrade", "--image", NEW)
    (server.volume / "auth.db").write_bytes(b"not a database" * 100)
    before, server.clock = (server.volume / "auth.db").read_bytes(), server.clock + 5
    place = su.PUT_IN_PLACE
    try:
        su.PUT_IN_PLACE = place.replace('"signalweave"', '"no-such-user"')
        code, text = cli(server, "rollback", backups(server)[0])
    finally:
        su.PUT_IN_PLACE = place
    assert code == 1 and "the server runs as before" in text and image_in_use(server) == NEW, text
    assert (server.volume / "auth.db").read_bytes() == before


@pytest.mark.parametrize("silent", [(), ("core",), ("core", "api")])
def test_the_logs_are_said_to_be_kept_only_if_they_are(server, silent):
    server.images[NEW] = (*server.images[NEW][:2], False, None)
    for s in silent:
        server.fail[f"--tail 500 {s}"] = lambda _: (125, "Error: no")
    code, text = cli(server, "upgrade", "--image", NEW)
    kept = {p.stem for p in backups(server)[0].glob("replaced-*/*.log")}
    assert code == 1 and kept == {"core", "api"} - set(silent), text
    assert ("The logs of the new version are in" in text) == (not silent), text
    assert ("logs of api, core could not be kept" in text) == (len(silent) == 2)
    assert ("logs of core could not be kept" in text) == (len(silent) == 1)


def older_acl(h):
    """The broker's rules of a version without command topics."""
    acl = h.tmp / "secrets" / "acl"
    acl.write_text("\n".join(ln for ln in acl.read_text().splitlines() if "commands" not in ln) + "\n")
    (h.tmp / "secrets" / "metrics-token").unlink()
    return {p: (p.read_bytes(), p.stat().st_mode) for p in (h.tmp / "secrets").rglob("*") if p.is_file()}


@pytest.mark.parametrize("fails", ["sick", "compose", "settings"])
def test_the_way_back_puts_back_every_file_the_upgrade_touched(server, monkeypatch, fails):
    before = older_acl(server) | {p: (p.read_bytes(), p.stat().st_mode) for p in [server.tmp / "signalweave.env"]}
    if fails == "sick":
        server.images[NEW] = (*server.images[NEW][:2], False, None)
    elif fails == "compose":
        server.fail["podman-compose"] = times(1)
    else:
        monkeypatch.setattr(su.si, "set_env_values", lambda *_: (_ for _ in ()).throw(OSError(28, "No space")))
    seen = []
    server.fail["podman rm"] = lambda _: None
    init = su.init_secrets.init
    monkeypatch.setattr(su.init_secrets, "init", lambda *a, **k: (init(*a, **k), seen.append(
        (server.tmp / "secrets/acl").read_text())))
    code, text = cli(server, "upgrade", "--image", NEW)
    assert "commands" in seen[0] and code == 1 and running(server), text
    now = {p: (p.read_bytes(), p.stat().st_mode) for p in (server.tmp / "secrets").rglob("*") if p.is_file()}
    assert now | {p: (p.read_bytes(), p.stat().st_mode) for p in [server.tmp / "signalweave.env"]} == before


def test_a_file_that_somebody_changed_meanwhile_is_left_alone(server):
    older_acl(server)
    acl = server.tmp / "secrets" / "acl"
    server.images[NEW] = (*server.images[NEW][:2], False, None)

    def edit(h):  # while the new version starts: its file is there, and the old one is not back yet
        del h.fail["podman-compose"]
        assert "commands" in acl.read_text()
        acl.write_text("of another person\n")
    server.fail["podman-compose"] = edit
    assert cli(server, "upgrade", "--image", NEW)[0] == 1 and acl.read_text() == "of another person\n"


def test_an_upgrade_keeps_the_accounts_and_rules_of_the_operator(server):
    """Nodes report and take commands afterwards: what this version needs is there too."""
    older_acl(server)
    d = server.tmp / "secrets"
    own = "user dashboard\ntopic read signalweave/v1/+/events\n"
    (d / "acl").write_text(own + (d / "acl").read_text())
    (d / "passwd").write_text((d / "passwd").read_text() + "dashboard:$6$abc$def\n")
    (d / "porch.password").unlink()  # it is on the node, and was taken off the server
    before = (d / "passwd").read_bytes(), (d / "clients.json").read_bytes()
    code, text = cli(server, "upgrade", "--image", NEW)
    acl = (d / "acl").read_text()
    assert code == 0 and acl.startswith(own), text
    assert all(f"topic {rule}\n" in acl for rule in (
        "write signalweave/v1/+/commands", "read signalweave/v1/porch/commands", "write signalweave/v1/porch/events"))
    assert ((d / "passwd").read_bytes(), (d / "clients.json").read_bytes()) == before
    assert not (d / "porch.password").exists() and (d / "metrics-token").exists()


def test_the_settings_of_the_shell_do_not_reach_compose(server, tmp_path, monkeypatch):
    monkeypatch.setenv("SW_IMAGE", "signalweave:1-abc")
    monkeypatch.setenv("SW_HOMEASSISTANT", "1")
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 0 and "Not used: SW_HOMEASSISTANT, SW_IMAGE" in text
    assert [a[1:3] for a in server.argv if a[0] == "podman-compose"] == [["--env-file", "/dev/null"]]
    for host, env in ((su.Host(), {"SW_API_PORT": "1"}), (su.Host(), {}), (su.si.Host(), {})):  # {}: only comments
        code, text = host.run([sys.executable, "-c", "import os; print({k: v for k, v in os.environ.items() if "
                                                     "k[:3] == 'SW_'})"], env=env)
        assert text == f"{env}\n"


def test_a_settings_file_in_utf_16_is_refused_with_what_to_do(server):
    env = server.tmp / "signalweave.env"
    env.write_bytes(env.read_text().encode("utf-16"))
    code, text = cli(server, "backup")
    assert code == 1 and f"{env} is not UTF-8 text" in text and "save it as UTF-8 without BOM" in text


@pytest.mark.parametrize("content", [None, b"SW_IMAGE=\xff\n"])
def test_a_dotenv_file_that_cannot_be_read_is_no_matter(tmp_path, monkeypatch, content):
    monkeypatch.setenv("SW_IMAGE", "signalweave:1-abc")
    (tmp_path / "compose.secure.yml").write_text("image: ${SW_IMAGE:-x}\n")
    (tmp_path / ".env").write_bytes(content or b"SW_IMAGE=y\n")

    def refused(path):
        raise PermissionError
    if content is None:
        monkeypatch.setattr(su.si, "read_env", refused)
    assert "Not used: SW_IMAGE" in su.si.not_used(tmp_path, {}, tmp_path / "signalweave.env")


@pytest.mark.parametrize("name", ["acl", "api.crt"])
def test_a_file_that_somebody_changed_while_the_others_were_written_is_left_alone(server, monkeypatch, name):
    """What the upgrade wrote is what counts, not what is there once it has written everything."""
    older_acl(server)
    server.images[NEW] = (*server.images[NEW][:2], False, None)
    (server.tmp / "secrets" / name).unlink()
    real = os.replace

    def replace(was, to):
        real(was, to)
        if Path(to).name == name:
            Path(to).write_text("of another person\n")
    monkeypatch.setattr(os, "replace", replace)
    assert cli(server, "upgrade", "--image", NEW)[0] == 1
    assert (server.tmp / "secrets" / name).read_text() == "of another person\n"
    assert not (server.tmp / "secrets" / "metrics-token").exists()


@pytest.mark.parametrize("breaks", ["core.db", "auth.db", "after"])
@pytest.mark.parametrize("journal", [False, True])
def test_a_replacement_that_fails_has_changed_no_data(server, breaks, journal):
    """The step reports what it reports: whether the files are those from before is looked at."""
    cli(server, "upgrade", "--image", NEW)
    for name in ("core.db", "auth.db"):
        (server.volume / name).write_bytes(b"not a database" * 100)
    if journal:
        (server.volume / "core.db-wal").write_bytes(b"x" * 5000)
    server.fail[" carry "] = lambda _: (0, "0 events carried over\n")
    before, server.clock = {p.name: p.read_bytes() for p in server.volume.iterdir()}, server.clock + 5
    place = su.PUT_IN_PLACE
    su.PUT_IN_PLACE = """import errno, os
real, left = os.replace, [%d]
def replace(a, b):
    if str(b).endswith("/%s") and left and left.pop(): raise OSError(errno.ENOSPC, "No space left on device")
    real(a, b)
os.replace = replace
""" % (breaks != "after", breaks) + place + ("\nsys.exit(1)" if breaks == "after" else "")
    try:
        code, text = cli(server, "rollback", backups(server)[0])
    finally:
        su.PUT_IN_PLACE = place
    if breaks == "after":  # it was done, whatever it says
        assert code == 3 and f"server_upkeep.py rollback {backups(server)[0]}" in text, text
        server.clock += 5
        code, text = cli(server, "rollback", backups(server)[0])
        assert code == 0 and image_in_use(server) == OLD and ids(server.volume / "core.db") == expected(*range(5))
    else:
        assert code == 1 and "the server runs as before" in text and image_in_use(server) == NEW, text
        assert {p.name: p.read_bytes() for p in server.volume.iterdir()} == before


def test_a_rollback_whose_containers_did_not_start_can_be_repeated(server):
    cli(server, "upgrade", "--image", NEW)

    def made_only(h):
        h.begin(OLD)
        for c in h.services.values():
            c["running"] = False
        return 125, "Error: no"
    server.fail["podman-compose"], server.clock = made_only, server.clock + 5
    code, text = cli(server, "rollback", backups(server)[0])
    assert code == 3 and f"server_upkeep.py rollback {backups(server)[0]}" in text, text
    server.fail.clear()
    server.clock += 5
    code, text = cli(server, "rollback", backups(server)[0])
    assert code == 0 and image_in_use(server) == OLD, text


def test_the_logs_of_the_old_containers_are_not_those_of_the_new_version(server):
    server.fail["podman-compose"] = times(1)
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and image_in_use(server) == OLD and "logs of the new version" not in text, text
    assert not list(backups(server)[0].glob("replaced-*/*.log"))


def test_an_image_of_a_changed_tree_can_be_given_by_its_name(server):
    server.git["status"] = " M apps/x.py"
    name = f"signalweave:{su.si.source_version(server)}"
    assert "T" in name
    server.images[name] = ("5" * 64, name.partition(":")[2], True, None)
    code, text = cli(server, "upgrade", "--image", name)
    assert code == 0 and image_in_use(server) == name, text


@pytest.mark.parametrize("podman", ["says otherwise", "says nothing"])
def test_as_it_was_is_said_only_after_a_look(server, podman):
    def press(h):
        h.fail.clear()
        os.kill(os.getpid(), signal.SIGTERM)
        if podman == "says nothing":
            h.fail["podman ps -a"] = lambda _: (125, "Error: no")
        else:
            h.services["api"]["running"] = False
    server.fail["git -C"] = press  # before anything is stopped
    code, text = cli(server, "upgrade")
    assert code == 3 and "NEEDS ATTENTION. Interrupted." in text and "The server is as it was." not in text
    assert ("did not say" in text) == (podman == "says nothing")


# ------------------------------------------------------------------------------------ an edge in the same stack

def without_an_edge(h, image=NEW):
    """Compose starts what it can, and reports the edge that did not start."""
    h.begin(image)
    return 125, "Error: no such device"


def test_an_upgrade_that_loses_the_edge_goes_back_with_it(server):
    server.begin(OLD, True)
    calls = times(1)
    server.fail["podman-compose"] = lambda h: without_an_edge(h) if calls(h) else None
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and "edge ran before or belongs to it, and does not run now" in text, text
    assert running(server) and server.services["edge"]["image"] == OLD
    server.fail["podman-compose"] = lambda h: without_an_edge(h, OLD)
    server.clock += 5
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 3 and "edge ran before or belongs to it, and does not run now" in text and "server runs" not in text


@pytest.mark.parametrize("extra", [[], ["--no-start"]])
def test_a_restore_without_its_edge_is_not_complete(server, extra):
    server.begin(OLD, True)
    assert cli(server, "backup")[0] == 0
    server.services = {}

    def compose(h):
        h.begin(OLD)
        for c in h.services.values():
            c["running"] = not extra
        return 125, "Error: no such device"
    server.fail["podman-compose"] = compose
    code, text = restore(server, backups(server)[0], *extra)
    assert code == 3 and "Restore complete" not in text and "--profile full up -d" in text
    assert ("edge does not" in text) == (not extra)


def test_an_edge_that_was_stopped_before_does_not_fail_an_upgrade(server):
    server.begin(OLD, True)
    server.services["edge"]["running"] = False
    server.fail["podman-compose"] = without_an_edge
    assert cli(server, "upgrade", "--image", NEW)[0] == 0


def test_a_failed_look_at_the_containers_leaves_no_empty_backup(server, monkeypatch):
    def profile(self):
        raise su.Stop("podman did not say which containers there are (podman ps -a).")
    monkeypatch.setattr(su.Upkeep, "profile", profile)
    code, text = cli(server, "backup")
    assert code == 1 and "did not say" in text and backups(server) == [] and running(server)


# --------------------------------------------------- what the containers, the backup and the caller say

FULL_STACK = {"mqtt", "core", "api", "edge"}
BEFORE = {  # services -> whether each runs
    "full": dict.fromkeys(FULL_STACK, True), "server": dict.fromkeys(FULL_STACK - {"edge"}, True),
    "edge stopped": {**dict.fromkeys(FULL_STACK, True), "edge": False}, "all stopped": dict.fromkeys(FULL_STACK, False),
    "down": {}, "only the broker": {"mqtt": True}}


def with_containers(h, before, image):
    h.services = {s: {"running": runs, "image": "broker" if s == "mqtt" else image}
                  for s, runs in BEFORE[before].items()}


def edit_manifest(h, **changes):
    path = backups(h)[0] / "backup.json"
    path.write_text(json.dumps({k: v for k, v in (json.loads(path.read_text()) | changes).items() if v is not None}))


def no_edge(h):
    """Compose, on a machine where the edge cannot start."""
    h.begin(OLD if h.services_wanted == OLD else NEW)
    return 125, "Error: no such device"


@pytest.mark.parametrize("edge", ["starts", "does not start"])
@pytest.mark.parametrize("volume", [False, True])
@pytest.mark.parametrize("recorded", ["full", "server", None])
@pytest.mark.parametrize("before", BEFORE)
def test_every_combination_for_the_edge_in_a_rollback(tmp_path, ready, before, recorded, volume, edge):
    h = quick(tmp_path / "x", ready, 0, True)
    assert do(h, "upgrade", "--image", NEW, "--to", h.tmp / "backups")[0] == 0
    edit_manifest(h, profile=recorded)
    with_containers(h, before, NEW)
    if volume:
        h.volumes.add("signalweave_edge-data")
    h.clock += 5
    h.services_wanted = OLD
    if edge != "starts":
        h.fail["podman-compose"] = no_edge
    code, text = do(h, "rollback", backups(h)[0])
    taken_down = before in ("down", "only the broker")
    # a power cut in the middle of compose leaves a server without its edge, and only the backup says that it had one
    full = "edge" in BEFORE[before] or recorded == "full" or taken_down and recorded is None and volume
    compose = next(a for a in h.argv[::-1] if a[0] == "podman-compose")
    assert ("full" in compose) == full
    if edge != "starts" and full and before != "edge stopped":
        assert code == 3 and "edge ran before or belongs to it, and does not run now" in text, text
        assert "--profile full up -d" in text and "Rollback complete" not in text
    else:
        assert code == 0 and "Rollback complete" in text and {"mqtt", "core", "api"} <= {
            s for s, c in h.services.items() if c["running"] and c["image"] != NEW}, text
        assert ("edge" in h.services) == (full and edge == "starts")
        assert ("Not running now: edge." in text) == (not h.services.get("edge", {}).get("running") and (
            recorded == "full" or "edge" in h.services or volume)), text


@pytest.mark.parametrize("volume", [False, True])
@pytest.mark.parametrize("before", BEFORE)
def test_a_backup_records_the_profile_and_leaves_the_containers_as_they_were(tmp_path, ready, before, volume):
    h = quick(tmp_path / "x", ready, 0, True)
    with_containers(h, before, OLD)
    if volume:
        h.volumes.add("signalweave_edge-data")
    code, text = do(h, "backup", "--to", h.tmp / "backups")
    assert code == 0 and {s: c["running"] for s, c in h.services.items()} == BEFORE[before], text
    taken_down = before in ("down", "only the broker")
    assert json.loads((backups(h)[0] / "backup.json").read_text())["profile"] == (
        "full" if "edge" in BEFORE[before] or taken_down and volume else "server")


@pytest.mark.parametrize("start", [True, False])
@pytest.mark.parametrize("given", [False, True])
@pytest.mark.parametrize("tags", ["name", "other name", "id only", "gone"])
@pytest.mark.parametrize("recorded", ["full", "server", None])
def test_every_combination_for_the_image_and_profile_of_a_restore(tmp_path, ready, recorded, tags, given, start):
    h = quick(tmp_path / "x", ready, 0, True)
    assert do(h, "backup", "--to", h.tmp / "backups")[0] == 0
    edit_manifest(h, profile=recorded)
    h.services = {}
    old = h.images[OLD]
    if tags != "name":  # the name was given to a newer image since
        h.images[OLD] = ("5" * 64, "newer", True, None)
    if tags in ("other name", "id only"):
        h.images["signalweave:mine" if tags == "other name" else old[0]] = old
    code, text = do(h, "restore", backups(h)[0], "--project", "second", "--secrets", h.tmp / "s2",
                    *(["--image", NEW] if given else []), *([] if start else ["--no-start"]), env="new.env")
    assert code == 0, text
    want = "2" * 64 if given else "3" * 64 if tags == "gone" else "1" * 64
    assert {h.images[c["image"]][0] for s, c in h.services.items() if s != "mqtt"} == {want}
    assert h.images[su.si.read_env(h.tmp / "new.env")["SW_IMAGE"]][0] == want
    assert any(a[1] == "build" for a in h.argv) == (tags == "gone" and not given)
    assert ("edge" in h.services) == (recorded == "full") and running(h) == start


def test_a_mixture_of_images_is_not_the_version_of_the_backup(tmp_path, ready):
    h = quick(tmp_path / "x", ready, 0, False)
    assert do(h, "upgrade", "--image", NEW, "--to", h.tmp / "backups")[0] == 0
    h.services["core"]["image"] = OLD  # a rollback that did not finish
    code, text = do(h, "upgrade", "--image", NEW, "--to", h.tmp / "backups")
    assert code == 1 and "run different images" in text and "Nothing was changed" in text
    h.clock += 5
    assert do(h, "rollback", backups(h)[0])[0] == 0 and image_in_use(h) == OLD
    with_containers(h, "server", OLD)
    su.si.set_env_value(h.tmp / "signalweave.env", "SW_IMAGE", NEW)
    code, text = do(h, "upgrade", "--image", OLD, "--to", h.tmp / "backups")
    assert code == 0 and "already runs" in text and f"names {NEW}" in text and f"Write SW_IMAGE={OLD}" in text
    h.clock += 5
    assert do(h, "rollback", backups(h)[0])[0] == 0 and image_in_use(h) == OLD


# ------------------------------------------------------------------------------------ two failures at once

def ill(h):
    """From the next start on, nothing gets healthy."""
    def start(h):
        for name in (OLD, NEW):
            h.images[name] = (*h.images[name][:2], False, None)
    h.fail["podman start"] = h.fail["podman-compose"] = start


SECOND = {
    "nothing": lambda h, mp: None,
    "the server is not healthy after the restart": lambda h, mp: ill(h),
    "podman does not start it": lambda h, mp: h.fail.update({"podman start": lambda _: (125, "Error: no")}),
    "the leftovers cannot be removed": lambda h, mp: mp.setattr(su.shutil, "rmtree", lambda *a, **k: None),
    "podman does not say what runs": lambda h, mp: h.fail.update({"podman start": lambda h: h.fail.update(
        {"podman ps -a": lambda _: (125, "Error: no")})}),
}
FIRST = {
    "copy of the events": ("recover /data/core.db /backup/core.db", lambda _: (1, "Refused: x.")),
    "copy of the accounts": ("recover /data/auth.db /backup/auth.db", lambda _: (1, "Refused: x.")),
    "check of the copy": ("verify /backup/core.db", lambda _: (1, "Refused: x.")),
    "other contents": ("verify /backup/core.db", lambda _: (0, "4 events, audit tail abc")),
    "stop": ("podman stop", lambda _: (125, "Error: no")),
    "volume in use": ("filter volume=", lambda h: setattr(h, "busy_volume", "someone")),
    "disk full": ("verify /backup/auth.db", lambda _: (_ for _ in ()).throw(OSError(28, "No space left on device"))),
    "a bug": ("verify /backup/auth.db", lambda _: (_ for _ in ()).throw(KeyError("a name"))),
    "signal": ("recover /data/auth.db /backup/auth.db", lambda _: os.kill(os.getpid(), signal.SIGTERM)),
}
SAID = {"other contents": "A copy changed", "stop": "podman stop failed", "volume in use": "Something else still uses",
        "disk full": "No space left on device", "a bug": "Failed: KeyError.", "signal": "Interrupted."}


def well(h):
    return all(h.services[s]["running"] and h.images[h.services[s]["image"]][2] for s in su.USING)


@pytest.mark.parametrize("action", ["backup", "upgrade"])
@pytest.mark.parametrize("second", SECOND)
@pytest.mark.parametrize("first", FIRST)
def test_two_failures_in_a_backup_are_both_said(tmp_path, ready, monkeypatch, action, first, second):
    h = quick(tmp_path / "x", ready, 0, True)
    word, answer = FIRST[first]
    h.fail[word] = answer
    with monkeypatch.context() as mp:
        SECOND[second](h, mp)
        code, text = do(h, action, *(["--image", NEW] if action == "upgrade" else []), "--to", h.tmp / "backups")
    end = text[text.rindex("\n\n"):]
    assert SAID.get(first, "Refused: x.") in end, text
    assert {c["image"] for s, c in h.services.items() if s != "mqtt"} == {OLD}
    assert "a name" not in text
    if second in ("nothing", "the leftovers cannot be removed"):
        assert well(h) and code == 1 and "ATTENTION" not in text, text
    else:
        assert code == 3 and "NEEDS ATTENTION" in end and "is as it was." not in text and "not healthy" in end, text
    assert bool(backups(h)) == (second == "the leftovers cannot be removed") == ("could not be removed" in text)
    assert not any((b / "backup.json").exists() for b in backups(h))


@pytest.mark.parametrize("second", ["nothing", "the server is not healthy after the restart",
                                    "podman does not start it", "podman does not say what runs"])
@pytest.mark.parametrize("before", ["full", "server", "all stopped", "down"])
@pytest.mark.parametrize("first", ["/check-core.db", "/check-auth.db", " carry ", "filter volume="])
def test_two_failures_in_a_rollback_are_both_said(tmp_path, ready, monkeypatch, first, before, second):
    h = quick(tmp_path / "x", ready, 0, True)
    assert do(h, "upgrade", "--image", NEW, "--to", h.tmp / "backups")[0] == 0
    with_containers(h, before, NEW)
    h.clock, h.refuses = h.clock + 5, first == " carry "
    h.fail[first] = lambda _: (1, "Snapshot failed (OSError). Check x.")
    if "volume" in first:
        h.busy_volume = h.fail.pop(first) and "someone"
    SECOND[second](h, monkeypatch)
    code, text = do(h, "rollback", backups(h)[0])
    end = text[text.rindex("\n\n"):]
    assert "The rollback was not done" in end and ("Something else" if "volume" in first else "(OSError)") in end, text
    assert su.si.read_env(h.tmp / "signalweave.env")["SW_IMAGE"] == NEW
    if before in ("all stopped", "down"):
        assert code == 1 and "is stopped as before" in end and not any(c["running"] for c in h.services.values()), text
    elif second == "nothing":
        assert code == 1 and "runs as before" in end and well(h) and image_in_use(h) == NEW, text
    else:
        assert code == 3 and "NEEDS ATTENTION" in end and "not healthy" in end and "runs as before" not in text, text


@pytest.mark.parametrize("first", ["why", "logs", "stop", "check", "place", "start", "ill"])
@pytest.mark.parametrize("bad", ["version", "health"])
def test_a_failed_upgrade_whose_way_back_fails_too(tmp_path, ready, bad, first):
    h = quick(tmp_path / "x", ready, 0, True)
    h.refuses = first == "place"
    if bad == "version":
        h.fail["build_info"] = lambda h: (0, "version other\n") if h.services["api"]["image"] == NEW else None
    else:
        h.images[NEW] = (*h.images[NEW][:2], False, None)

    def on_new(answer):
        return lambda h: answer if h.services["core"]["image"] == NEW else None

    def start(h):
        if h.services["core"]["image"] != NEW:
            return None
        if first == "ill":
            h.images[OLD] = (*h.images[OLD][:2], False, None)
            return None
        return 125, "Error: no"
    word = {"logs": "podman logs", "stop": "podman stop", "check": "/check-core.db", "place": "who = pwd.getpwnam",
            "start": "podman-compose", "ill": "podman-compose"}.get(first)
    if word:
        h.fail[word] = start if first in ("start", "ill") else on_new((1, "Snapshot failed (OSError). Check x."))
    code, text = do(h, "upgrade", "--image", NEW, "--to", h.tmp / "backups")
    assert "The new version is not in order: " in text and (backups(h)[0] / "backup.json").exists()
    if first in ("why", "logs"):  # logs that cannot be kept are no reason to stay on the new version
        assert code == 1 and image_in_use(h) == OLD and well(h) and f"the server runs {OLD} again" in text, text
    else:
        assert code == 3 and "NEEDS ATTENTION. Going back did not finish" in text and "again. The logs" not in text
        assert str(backups(h)[0]) in text[text.rindex("\n\n"):], text


@pytest.mark.parametrize("second", ["nothing", "volume", "files"])
@pytest.mark.parametrize("first", ["secrets", "volume", "timeout", "data", "verify", "disk full", "signal"])
def test_two_failures_in_a_restore_are_both_said(tmp_path, ready, monkeypatch, first, second):
    h = quick(tmp_path / "x", ready, 0, True)
    assert do(h, "backup", "--to", h.tmp / "backups")[0] == 0
    h.services = {}

    def late(h):
        h.volumes.add("second_core-data")
        h.volume = h.tmp / "second_core-data"
        h.volume.mkdir()
        return 125, "Error: no answer"

    def full(_):
        raise OSError(28, "No space left on device")
    if first == "secrets":
        monkeypatch.setattr(su.Upkeep, "put_secrets", lambda self, source, secrets, manifest, made: (
            secrets.mkdir(), made.append(secrets), full(None)))
    else:
        h.fail.update({"volume": {"volume create": lambda _: (125, "Error: no")}, "timeout": {"volume create": late},
                       "data": {" restore ": lambda _: (1, "Refused: x.")}, "disk full": {" restore ": full},
                       "verify": {" verify ": lambda _: (0, "4 events, audit tail abc")},
                       "signal": {" restore ": lambda _: os.kill(os.getpid(), signal.SIGTERM)}}[first])
    if second == "volume":
        h.fail["volume rm"] = lambda _: (125, "Error: no")
    with monkeypatch.context() as mp:
        if second == "files":
            mp.setattr(su.shutil, "rmtree", lambda *a, **k: None)
        code, text = do(h, "restore", backups(h)[0], "--project", "second", "--secrets", h.tmp / "s2", env="new.env")
    said = {"secrets": "No space left", "volume": "podman volume failed", "timeout": "not known who made it",
            "data": "Refused: x.", "verify": "not what the backup says", "disk full": "No space left",
            "signal": "Interrupted"}[first]
    assert said in text, text
    made = [str(p) for p in (h.tmp / "s2", h.tmp / "new.env") if p.exists()]
    if first != "timeout" and "second_core-data" in h.volumes:
        made.append("second_core-data")
    assert code == (3 if made else 1) and all(m in text for m in made), text
    if made:
        assert "could not be removed" in text and "Nothing of this restore is left" not in text
    assert not h.services


@pytest.mark.parametrize("volume", ["of a server", "of a restore"])
def test_no_command_that_deletes_data_is_given_for_a_volume_that_no_restore_made(server, made, volume):
    """A server that was taken down, a wrong --project or --env-file, and secrets left by another try."""
    (server.tmp / "s2").mkdir()
    (server.tmp / "s2" / su.UNFINISHED).touch()
    server.volumes.add("second_core-data")
    if volume == "of a restore":
        server.labels["second_core-data"] = "20260101T000000Z"
    code, text = restore(server, made)
    assert code == 1 and "never writes over" in text
    assert ("podman volume rm" in text) == (volume == "of a restore")


def test_secrets_outside_the_source_tree_are_put_back_too(server, monkeypatch):
    before = older_acl(server)
    server.fail["podman-compose"] = times(1)
    replace, full = su.init_secrets.replace, [False]

    def refuse(path, data, mode):
        if full[0]:
            raise OSError(28, "No space left on device")
        replace(path, data, mode)
    monkeypatch.setattr(su.init_secrets, "replace", refuse)
    init = su.init_secrets.init
    monkeypatch.setattr(su.init_secrets, "init", lambda *a, **k: (init(*a, **k), full.__setitem__(
        0, True)))
    monkeypatch.setattr(su.si, "set_env_values", lambda *_: (_ for _ in ()).throw(OSError(28, "No space")))
    code, text = cli(server, "upgrade", "--image", NEW)
    acl = server.tmp / "secrets" / "acl"
    assert code == 3 and running(server) and f"cp {backups(server)[0]}/secrets/acl {acl}" in text, text
    next_command(server, text, "signalweave.env")
    assert (acl.read_bytes(), acl.stat().st_mode) == before[acl]


def test_the_commands_after_a_restore_that_did_not_start_can_be_pasted(server, made):
    server.images[OLD] = (*server.images[OLD][:2], False, None)
    code, text = cli(server, "restore", made, "--project", "second", "--secrets", server.tmp / "it's s2",
                     env="second site.env")
    assert code == 3, text
    lines = {k: shlex.split(re.search(rf"To {k} it[^:]*: (.*)", text)[1]) for k in ("start", "remove")}
    settings = str(server.tmp / "second site.env")
    assert lines["start"][:5] == ["podman-compose", "--env-file", settings, "-p", "second"]
    assert lines["remove"][2] == settings and lines["remove"][-5:] == [
        "&&", "rm", "-r", str(server.tmp / "it's s2"), settings]


def test_two_restores_of_one_project_in_the_same_second(server, made):
    """The other one makes the volume between the check that there is none and our own try."""
    def other(h):
        h.fail.clear()
        code, text = cli(h, "restore", made, "--project", "second", "--secrets", h.tmp / "s3", env="third.env")
        assert code == 0, text
        h.fail[" restore "] = lambda _: (1, "Refused: x.")  # if ours went on, it would fail and clean up
    server.fail["volume create"] = other
    code, text = restore(server, made)
    assert code == 1 and "podman volume failed" in text, text
    assert "second_core-data" in server.volumes and ids(server.volume / "core.db") == expected(*range(5))
    assert not (server.tmp / "s2").exists() and (server.tmp / "s3").is_dir() and running(server)


def test_two_runs_in_the_same_second_name_their_containers_apart(server):
    """A step without an answer removes its container by name."""
    names = []
    for to in ("a", "b"):
        server.argv.clear()
        server.clock = 0.0
        assert cli(server, "backup", "--to", server.tmp / to)[0] in (0, 1)
        names.append({a[a.index("--name") + 1] for a in server.argv if "--name" in a})
    assert names[0] and names[1] and not names[0] & names[1]


@pytest.mark.parametrize("edge", ["made, not started", "not made"])
def test_an_edge_that_was_added_after_the_backup_is_named_until_it_runs(server, edge):
    assert cli(server, "upgrade", "--image", NEW)[0] == 0
    server.begin(NEW, True)
    server.volumes.add("signalweave_edge-data")

    def without(h):
        h.begin(OLD, True)
        if edge == "not made":
            del h.services["edge"]
        else:
            h.services["edge"]["running"] = False
        return 125, "Error: no such device"
    server.fail["podman-compose"], server.clock = without, server.clock + 5
    assert cli(server, "rollback", backups(server)[0])[0] == 3
    server.fail.clear()
    code, text = cli(server, "rollback", backups(server)[0])
    assert "already runs" in text and "Not running now: edge." in text and "--profile full up -d" in text, text
    next_command(server, text, "signalweave.env")
    assert fine(server, "signalweave.env")
    code, text = cli(server, "rollback", backups(server)[0])
    assert code == 1 and "already runs" in text and "Not running now" not in text


def test_a_stopped_container_of_another_profile_is_named_too(server):
    assert cli(server, "upgrade", "--image", NEW)[0] == 0
    server.services["prometheus"] = {"id": "p1", "running": False, "image": "broker"}
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 0 and "Not running now: prometheus." in text and "podman start p1" in text, text


@pytest.mark.parametrize("value, becomes, said", [
    ("{old}/commands/porch.key", "{new}/commands/porch.key", False),
    ("{old}/../secrets/commands/porch.key", "{new}/commands/porch.key", False),
    ("'{old}/commands/porch.key'", "{new}/commands/porch.key", False),
    ("{tree}/commands/porch.key", "{new}/commands/porch.key", False),
    ("~/secrets/commands/porch.key", "{new}/commands/porch.key", False),
    ("{old}", "{new}", False),
    ("{old}/gone.key", "{new}/gone.key", True),
    ("{old}-other/porch.key", "{old}-other/porch.key", True),
    ("/elsewhere{old}/commands/porch.key", "/elsewhere{old}/commands/porch.key", True),
    ("/elsewhere/secrets/commands/porch.key", "/elsewhere/secrets/commands/porch.key", True),
    ("./secrets/commands/porch.key", "./secrets/commands/porch.key", True),
    ("./keys/porch.key", "./keys/porch.key", True),
    ("/dev/null", "/dev/null", False),
    ("Europe/Berlin", "Europe/Berlin", False)])
@pytest.mark.parametrize("written", ["{old}", "{tree}", "~/secrets"])
@pytest.mark.parametrize("record", [True, False])
def test_a_restore_moves_the_paths_that_lay_in_the_secrets_directory(server, monkeypatch, value, becomes, said, written,
                                                                     record):
    """As compose reads them, however they are written. Without the record in the backup nothing is guessed."""
    monkeypatch.setenv("HOME", str(server.tmp))
    names = {"old": server.tmp / "secrets", "new": server.tmp / "s2",
             "tree": os.path.relpath(server.tmp / "secrets", ROOT)}
    key = "SW_TIMEZONE" if value.startswith("Europe") else "SW_COMMAND_KEY"
    env = server.tmp / "signalweave.env"
    env.write_text(f"SW_SECRETS={written.format(**names)}\nSW_API_PORT=8443\n{key}={value.format(**names)}\n")
    code, text = cli(server, "backup")
    assert code == 0, text
    made = backups(server)[0]
    if record:  # nor does it matter where the restore runs
        monkeypatch.setenv("HOME", "/nowhere")
    else:
        doc = json.loads((made / "backup.json").read_text())
        del doc["paths"]
        becomes, said = value, value not in ("/dev/null", "Europe/Berlin")
        (made / "backup.json").write_text(json.dumps(doc))
    server.services = {}
    code, text = restore(server, made)
    assert code == 0, text
    assert su.si.read_env(server.tmp / "new.env")[key] == becomes.format(**names)
    assert (f"{key}=" in text) == said, text


def test_a_signal_after_the_settings_were_written_does_not_cost_the_restore(server, made, monkeypatch):
    real = su.write_new

    def write(path, *args):
        real(path, *args)
        if path.name == "new.env":
            os.kill(os.getpid(), signal.SIGTERM)
    monkeypatch.setattr(su, "write_new", write)
    code, text = restore(server, made)
    assert code == 3 and "The data was restored completely" in text and "up -d" in text, text
    assert ids(server.volume / "core.db") == expected(*range(5)) and (server.tmp / "new.env").exists()
    assert (server.tmp / "s2" / "ca.key").exists() and not (server.tmp / "s2" / su.UNFINISHED).exists()


def test_a_second_try_in_the_same_second_leaves_what_the_first_one_kept(tmp_path, ready, monkeypatch):
    h = quick(tmp_path / "a b", ready, 0, True)
    upgraded(h, True)
    (made,) = backups(h)
    with monkeypatch.context() as mp:
        mp.setattr(su.si, "set_env_values", lambda *_: (_ for _ in ()).throw(OSError(28, "No space")))
        code, text = do(h, "rollback", made)
    assert code == 3 and "The snapshot is in place" in text, text
    (first,) = made.glob("replaced-*")
    (first / "core.db").write_bytes(b"the replaced one")
    kept = tree(first)
    h.clock, h.fail["podman-compose"] = 5, lambda _: (125, "Error: no")
    code, text = do(h, "rollback", made)
    assert code == 1 and "was not done" in text, text
    assert tree(first) == kept and list(made.glob("replaced-*")) == [first]


# ----------------------------------------------------------- after any failure: the same command once more

def every_call(tmp_path, ready, how, prepare, args, env="signalweave.env"):
    """(host, exit status, output) with each call of podman and compose going wrong in turn. `refused`: it does
    nothing. `late`: it does its work, and no answer comes. `dead`: from then on none does anything. `no edge` and
    `not started`: from then on compose leaves the edge out, or makes the containers and starts none."""
    of_compose = how in ("no edge", "not started")
    for at in range(1, 300):
        h = quick(tmp_path / f"run {at}", ready, 0, True)
        prepare(h)
        given, real, calls = args(h), h.run, []

        def run(cmd, *a, h=h, at=at, real=real, calls=calls, **kw):
            if cmd[0] not in (("podman-compose",) if of_compose else ("podman", "podman-compose")):
                return real(cmd, *a, **kw)
            calls.append(cmd)
            if len(calls) == at and how == "late":
                real(cmd, *a, **kw)
                return None
            if of_compose and len(calls) >= at:
                real(cmd, *a, **kw)
                for s, c in list(h.services.items()):
                    if how == "not started":
                        c["running"] = False
                    elif s == "edge":
                        del h.services[s]
                return 1, "Error: no"
            if len(calls) == at or how == "dead" and len(calls) > at:
                return (1 if cmd[1] == "run" else 125), "Error: no"
            return real(cmd, *a, **kw)
        h.run = run
        code, text = do(h, *given, env=env)
        h.run = real
        if len(calls) < at:
            assert of_compose or at > 15, "the calls are not counted"
            return
        yield h, code, text
        shutil.rmtree(h.tmp)
    raise AssertionError("it never ends")


def fine(h, env):
    """All four run, core, the dashboard and the edge with the one image that the settings file names."""
    images = {c["image"] for s, c in h.services.items() if s != "mqtt"}
    return set(h.services) == FULL_STACK and running(h) and len(images) == 1 and h.images[min(images)][2] and (
        h.tmp / env).exists() and h.ident(su.si.image_of(su.si.read_env(h.tmp / env))) in images


def next_command(h, text, env):
    """Do what the output says comes next, read as a shell reads it. What it did, or None if it names nothing."""
    done, word = [], r"(?:'[^']*'|[^\s',])+"
    for line in re.findall(rf"\bcp {word} {word}", text):
        done.append(shutil.copyfile(*shlex.split(line)[1:]))
    edge = "If it should run" in text and "Upgrade complete" in text  # that one also says how to go back
    rollback = rf"python3 scripts/server_upkeep\.py rollback {word}(?: --env-file {word})?"
    if not edge and (back := re.search(rollback, text)):
        given = shlex.split(back[0])
        assert len(given) == 6 and Path(given[5]) == h.tmp / env, back[0]
        h.clock += 5
        do(h, *given[2:4], env=env)
        done.append("rollback")
    elif up := re.search(rf"podman-compose --env-file {word} -p .*? up -d", text):
        given = shlex.split(up[0])
        assert given[3::2][:4] == ["-p", "-f", "--profile", "up"], up[0]
        h.run(["podman-compose", "-p", given[4], "--profile", given[8], "up", "-d"], env={
            "SW_IMAGE": su.si.image_of(su.si.read_env(Path(given[2])))})
        done.append("up")
    else:
        for volume in re.findall(r"podman volume rm (\S+?),? ", text + " "):
            done.append(h.run(["podman", "volume", "rm", volume]))
        for line in re.findall(rf"\brm -r {word}", text):
            done.append(shutil.rmtree(shlex.split(line)[2]))
    return done


CASES = {  # action -> what is there before it, its arguments, its settings file
    "backup": (lambda h: None, lambda h: ("backup", "--to", h.tmp / "backups")),
    "upgrade": (older_acl, lambda h: ("upgrade", "--image", NEW, "--to", h.tmp / "backups")),
    "upgrade, sick": (lambda h: h.images.update({NEW: (*h.images[NEW][:2], False, None)}),
                      lambda h: ("upgrade", "--image", NEW, "--to", h.tmp / "backups")),
    "rollback": (lambda h: upgraded(h, False), lambda h: ("rollback", backups(h)[0])),
    "rollback, snapshot": (lambda h: upgraded(h, True), lambda h: ("rollback", backups(h)[0])),
    "restore": (lambda h: backed_up(h), lambda h: (
        "restore", backups(h)[0], "--project", "second", "--secrets", h.tmp / "s2")),
}


def upgraded(h, refuses):
    assert do(h, "upgrade", "--image", NEW, "--to", h.tmp / "backups")[0] == 0
    h.clock, h.refuses = h.clock + 5, refuses


def backed_up(h):
    assert do(h, "backup", "--to", h.tmp / "backups")[0] == 0
    h.services = {}


@pytest.mark.parametrize("cause", ["signal", "write", "full disk", "refused", "late", "dead", "no edge",
                                   "not started"])
@pytest.mark.parametrize("case", CASES)
def test_after_any_failure_the_same_command_ends_well_or_says_what_does(tmp_path, ready, monkeypatch, case, cause):
    (prepare, args), env = CASES[case], "new.env" if case == "restore" else "signalweave.env"
    if cause == "signal":
        runs = every_step(tmp_path, ready, True, prepare, args, env)
    elif cause in ("write", "full disk"):
        runs = every_write(tmp_path, ready, monkeypatch, cause == "full disk", prepare, args, env)
    else:
        runs = every_call(tmp_path, ready, cause, prepare, args, env)
    for h, code, text in runs:
        h.at, h.images[NEW] = 0, (*h.images[NEW][:2], True, None)
        story, given = [text], args(h)
        assert code != 3 or re.search(r"up -d|rollback ['/]|rm -r|volume rm|\bcp ", text), text
        assert code or fine(h, env), text
        for _ in range(3):
            h.clock += 5
            code, text = do(h, *given, env=env)
            story.append(f"--- again: {code}\n{text}")
            if fine(h, env) and (code == 0 or "already runs" in text or "To start it" in text):
                break
            did = next_command(h, text, env)
            story.append(f"--- did {did}")
            assert did, "\n".join(story)
            if fine(h, env):
                break
        else:
            raise AssertionError("\n".join(story))


# ------------------------------------------------------------------------------------------------ the runner

def test_git_ignores_the_secrets_and_settings_of_a_documented_second_project():
    """A restore writes every key of the server there, and upgrades are done with git in the same tree."""
    text = (ROOT / "docs/DEPLOYMENT.md").read_text()
    secrets, envs = (set(re.findall(rf"--{flag}\s+(?!<)([\w.-]+)", text)) for flag in ("secrets", "env-file"))
    assert "second-secrets" in secrets and "second.env" in envs
    paths = [f"{d}/{n}" for d in secrets for n in ("ca.key", "commands/node-pi.key")] + sorted(envs)
    done = subprocess.run(["git", "-C", str(ROOT), "check-ignore", *paths], capture_output=True, text=True)
    if done.returncode == 128:
        pytest.skip("not a git checkout")
    assert set(done.stdout.split()) == set(paths)


def test_the_documented_compose_commands_name_the_project():
    """Init makes the project `signalweave`. Without -p compose takes the name of the directory: `down` would miss the
    server that is meant, and `up` would start a second, empty one."""
    found = [ln for doc in ("DEPLOYMENT", "OPERATOR-HANDBOOK") for ln in (
        ROOT / f"docs/{doc}.md").read_text().splitlines() if "podman-compose --env-file" in ln]
    assert len(found) >= 4 and not [ln for ln in found if f"-p {su.si.PROJECT} " not in ln]


def test_the_documented_commands_that_stop_a_server_stop_an_edge_beside_it_too():
    text = (ROOT / "docs/DEPLOYMENT.md").read_text() + (ROOT / "docs/INSTALL.md").read_text()
    found = re.findall(r"podman-compose [^`]*?--profile\s+(\w+)\s+(?:down|stop)\b", text)
    assert found and set(found) == {"full"}


def test_a_timeout_ends_the_helpers_of_the_command_too(tmp_path):
    mark = tmp_path / "late"
    got = su.Host().run(["sh", "-c", f"(sleep 2; touch {mark}) & wait"], timeout=0.3)
    assert got is None
    subprocess.run(["sleep", "2.5"], check=True)
    assert not mark.exists()


def test_signals_do_not_stop_the_way_back():
    signals = su.Signals()
    with signals.held():
        signals.note()
        signals.check()
        assert not signals.pending()
    assert signals.pending()
    with pytest.raises(su.Interrupted):
        signals.check()
    signals.note()
    signals.check()  # once only


def test_a_signal_ends_a_command_that_runs_and_its_helpers_unless_it_is_held(tmp_path):
    host, signals, mark = su.Host(), su.Signals(), tmp_path / "late"
    host.interrupted = signals.pending
    signals.note()
    assert host.run(["sh", "-c", f"(sleep 1; touch {mark}) & wait"], timeout=20) is None
    subprocess.run(["sleep", "1.3"], check=True)
    assert not mark.exists()
    with signals.held():
        assert host.run(["sh", "-c", "read x; sleep 0.7; echo $x"], timeout=20, input="given\n") == (0, "given\n")
