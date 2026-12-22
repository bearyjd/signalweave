"""scripts/server_upkeep.py with a faked podman. `podman run` really runs the command, with /data and /backup mapped to
temporary directories, so the snapshot tool, the copies and the way back are the real ones. The real stack is in
tests/server_upkeep_smoke.sh."""
import fcntl
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService
from signalweave_events import make_event

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("server_upkeep", ROOT / "scripts/server_upkeep.py")
su = importlib.util.module_from_spec(spec)
sys.modules["server_upkeep"] = su
spec.loader.exec_module(su)

pytestmark = [pytest.mark.sqlite_only(reason="SQLite file operations; the command refuses PostgreSQL"),
              pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")]
NOW = datetime(2026, 1, 6, tzinfo=timezone.utc)
PW = "correct horse battery"
OLD, NEW = "signalweave:local", "signalweave:new"
READS = {"ps", "inspect", "image inspect", "volume inspect", "exec", "logs", "run", "info"}


def event(n):
    return make_event(sensor_id="wx", node_id="porch", event_type="weather.observation", adapter="test",
                      when=NOW + timedelta(minutes=n), synthetic=True, metadata={"temp_c": n % 30, "raining": False})


class Podman(su.Host):
    """One project. An image is (id, version, healthy, what it does to the database when it starts)."""

    def __init__(self, tmp):
        self.tmp, self.volume, self.argv, self.clock = tmp, tmp / "volume", [], 0.0
        self.images = {OLD: ("1" * 64, None, True, None), NEW: ("2" * 64, "new", True, None)}
        self.services: dict[str, dict] = {}
        self.busy_volume, self.fail, self.volumes, self.started = "", {}, set(), 0
        self.git = {"rev-parse": "a" * 12, "status": ""}

    def which(self, name):
        return None if name == "docker" else f"/fake/{name}"

    def now(self):
        return NOW + timedelta(seconds=self.clock)

    def monotonic(self):
        return self.clock

    def sleep(self, s):
        self.clock += s

    def port_free(self, addr, port):
        return port != 1

    def ident(self, name):
        return next((n for n, v in self.images.items() if name in (n, v[0])), None)

    def begin(self, image):
        self.started += 1
        act = self.images[image][3]
        for s in ("core", "api"):
            self.services[s] = {"running": True, "image": image}
        if act:
            act(self.volume / "core.db")

    def run(self, cmd, timeout=15, input=None, env=None, cwd=None):
        if cmd[0] in ("openssl",):
            return super().run(cmd, timeout)
        self.argv.append(list(cmd))
        for word, do in self.fail.items():
            if word in " ".join(cmd):
                got = do(self)
                if got is not None:
                    return got
        if cmd[0] == "git":
            return 0, self.git[cmd[3]] + "\n"
        if cmd[0] == "podman-compose":
            if "--no-start" not in cmd:
                self.begin(self.ident(env["SW_IMAGE"]))
            return 0, ""
        assert cmd[0] == "podman", cmd
        verb = cmd[1] if cmd[1] not in ("image", "volume") else " ".join(cmd[1:3])
        last = cmd[-1]
        if verb == "ps":
            if "-q" in cmd:
                return 0, self.busy_volume
            return 0, json.dumps([{"Id": s, "State": "running" if c["running"] else "exited", "Image": c["image"],
                                   "ImageID": self.images[c["image"]][0],
                                   "Labels": {"com.docker.compose.service": s}} for s, c in self.services.items()])
        if verb == "image inspect":
            name = self.ident(last)
            if not name:
                return 125, "no such image"
            version = self.images[name][1]
            return 0, self.images[name][0] if ".Id" in cmd[4] else json.dumps(
                [f"SW_VERSION={version}"] if version else [])
        if verb == "volume inspect":
            return (0, "{}") if last in self.volumes else (125, "no such volume")
        if verb == "volume create":
            self.volumes.add(last)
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
            c = self.services[last]
            fine = self.images[c["image"]][2]
            return 0, f"running {'healthy' if fine else 'unhealthy'}" if c["running"] else "exited "
        if verb == "stop":
            for c in self.services.values():
                c["running"] = False
            return 0, ""
        if verb == "start":
            self.started += 1
            for c in self.services.values():
                c["running"] = True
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
        assert "/data" not in maps or su.PROBE in argv or not any(c["running"] for c in self.services.values()), \
            "the database is touched while the server runs"
        argv = [a.replace('pwd.getpwnam("signalweave")', "pwd.getpwuid(os.getuid())") for a in argv]
        for dst in sorted(maps, key=len, reverse=True):
            argv = [a.replace(dst, maps[dst]) for a in argv]
        done = subprocess.run([sys.executable, *argv[1:]], capture_output=True, text=True,
                              env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
        return done.returncode, done.stdout + done.stderr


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


@pytest.fixture
def server(tmp_path):
    h = Podman(tmp_path)
    h.volume.mkdir()
    h.volumes.add("signalweave_core-data")
    store(h.volume / "core.db", range(5))
    AuthStore(str(h.volume / "auth.db")).set_user("ada", PW, "admin")
    su.init_secrets.init(tmp_path / "secrets", ["porch"], ["192.168.1.50"])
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
    return {" ".join(a[1:3]) if a[1] in ("image", "volume") else a[1] for a in h.argv if a[0] == "podman"} | {
        a[0] for a in h.argv if a[0] not in ("podman", "git")}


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
    assert {p.name for p in aside.iterdir()} == {"core.db", "core.log", "api.log"}
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in aside.iterdir())
    assert sorted(p.name for p in server.volume.iterdir()) == ["auth.db", "core.db"]


def test_a_failed_upgrade_with_the_same_schema_keeps_the_database(server):
    newer(server, range(5, 12), None)
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and "Kept as it is: 12 events now, 5 in the snapshot" in text
    assert ids(server.volume / "core.db") == expected(*range(12)) and running(server)


def test_a_new_version_that_reports_another_version_is_not_accepted(server):
    server.fail["build_info"] = lambda h: (0, "version other\n") if h.services["api"]["image"] == NEW else None
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and "reports another version" in text and server.services["api"]["image"] == OLD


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


# ------------------------------------------------------------------------------------------------ the runner

def test_a_timeout_ends_the_helpers_of_the_command_too(tmp_path):
    mark = tmp_path / "late"
    got = su.Host().run(["sh", "-c", f"(sleep 2; touch {mark}) & wait"], timeout=0.3)
    assert got is None
    subprocess.run(["sleep", "2.5"], check=True)
    assert not mark.exists()


def test_signals_do_not_stop_the_way_back():
    with su.undisturbed():
        os.kill(os.getpid(), signal.SIGINT)
        os.kill(os.getpid(), signal.SIGHUP)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
