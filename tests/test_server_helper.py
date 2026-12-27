"""scripts/server_helper.py with a faked podman and a faked systemd: the start after a reboot, and going back
first if a command of server_upkeep.py was cut off (at each step: test_server_power_cuts.py). No unit is installed
and no container is touched."""
import io
import json
import os
import pickle
import shlex
import signal
import stat
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[1] / "scripts")]
import server_helper as sh  # noqa: E402
from test_server_upkeep import (  # noqa: E402, F401 - two are fixtures
    NEW,
    OLD,
    Quick,
    backups,
    do,
    image_in_use,
    no_real_fsync,
    python,
    quick,
    ready,
    su,
)

pytestmark = pytest.mark.sqlite_only(reason="the server commands refuse PostgreSQL")
UNIT = "signalweave-server-signalweave.service"


class Machine(Quick):
    """One that can lose its power. A container needs others, and podman starts those with it."""
    needs = {"core": ("mqtt",), "api": ("mqtt", "core")}
    cut, address, linger_on, unit_runs = 0, True, True, False
    skew = booted = 0
    systemd, typed, said_at = (), "", (0, 0)  # `said_at`: how much was said when a snapshot was last put in place

    def tick(self):
        super().tick()
        if self.cut and self.step == self.cut:
            with open(self.tmp / "at the cut", "wb") as f:
                pickle.dump({k: v for k, v in vars(self).items() if k != "interrupted"}, f)
            os._exit(9)

    def now(self):
        """The clock can be wrong for a while after the start."""
        return super().now() + timedelta(seconds=self.skew if self.clock < self.booted + 40 else 0)

    def linger(self):
        return self.linger_on

    def own_address(self, addr):
        return self.address

    def run(self, cmd, *args, **kw):
        if cmd[0] == "systemctl":
            self.systemd += (" ".join(cmd[2:]),)
            if "is-active" in cmd:
                return (0 if self.unit_runs else 3), ""
            self.unit_runs = "restart" in cmd or self.unit_runs and "disable" not in cmd
            return (1, "Failed to connect to bus") if self.fail.get("systemctl") else (0, "")
        if cmd[:2] == ["podman", "inspect"] and "Dependencies" in cmd[3]:
            if ".Dependencies" in self.fail:
                return self.fail[".Dependencies"](self)
            service = cmd[-1].rpartition("-")[0]
            return 0, json.dumps([self.services[s]["id"] for s in self.needs.get(service, ()) if s in self.services])
        got = super().run(cmd, *args, **kw)
        if cmd[:2] == ["podman", "start"] and got and got[0] == 0:
            for ident in cmd[2:]:
                for s in self.needs.get(ident.rpartition("-")[0], ()):
                    self.services[s]["running"] = True
        return got

    def box(self, cmd):
        if su.PUT_IN_PLACE in cmd:
            self.said_at = len(self.typed), len(log(self))
        asked = (su.STEPS_LOST, su.LIMITS_LOST, su.GIVEN_LOST)
        return (0, "0\n") if any(q in cmd for q in asked) else super().box(cmd)

    def write(self, text):
        if not sys._getframe(1).f_code.co_filename.endswith("server_helper.py"):  # that is no terminal
            self.typed += text
        return super().write(text)

    def small(self, cmd, said, timeout=90, most=20_000):
        """`podman exec` in core's container: the script runs for real, on the database in the volume."""
        self.tick()
        self.argv.append(cmd)
        assert cmd[:3] == ["podman", "exec", "-i"] and cmd[4:6] == ["python", "-c"] and len(cmd) == 7
        assert self.container(cmd[3])["running"] and cmd[3].startswith("core-")
        if "small" in self.fail:
            return self.fail["small"](self)
        script = cmd[6].replace("/data/", f"{self.volume}/")
        code, text = python(["-c", f"import io, sys\nsys.stdin = io.StringIO({said!r})\n{script}"])
        self.tick()
        return text if code == 0 else None

    def power(self, seconds=900):
        """It goes, and comes back."""
        for c in self.services.values():
            c["running"] = False
        self.boot_id += "+"
        self.booted = self.clock + seconds
        self.clock += seconds
        self.argv.clear()


def machine(tmp, base, full=False):
    h = quick(tmp, base, 0, full)
    h.__class__ = Machine
    h.started = 0
    return h


def cli(h, action, *extra):
    out = io.StringIO()
    if action == "install":
        extra = ("--env-file", h.tmp / "signalweave.env", *extra)
    return sh.main([action, *map(str, extra)], h, out), out.getvalue()


def helper(h):
    """A new start of the program."""
    got = sh.Helper(h, "signalweave", h)
    got.begin()
    return got


def turns(h, n=8, one=None):
    one = one or helper(h)
    for _ in range(n):
        one.turn()
        h.clock += sh.EVERY_S
    return one


def state(h, name):
    return su.kept(h.home() / ".local/state/signalweave/signalweave" / name)


def log(h):
    path = h.home() / ".local/state/signalweave/signalweave/helper.log"
    return path.read_text() if path.exists() else ""


def up(h):
    return {s for s, c in h.services.items() if c["running"]}


@pytest.fixture(scope="module")
def base(ready):  # noqa: F811
    return ready


@pytest.fixture
def server(tmp_path, base):
    h = machine(tmp_path / "server", base, full=True)
    code, text = cli(h, "install")
    assert code == 0, text
    return h


# ------------------------------------------------------------------------------------------- install and remove

def test_install_writes_one_unit_and_runs_nothing_as_root(server):
    unit = server.home() / ".config/systemd/user" / UNIT
    text = unit.read_text()
    (line,) = [ln for ln in text.splitlines() if ln.startswith("ExecStart=")]
    assert shlex.split(line.removeprefix("ExecStart="))[1:] == [
        "-I", str(sh.ROOT / "scripts/server_helper.py"), "run", "--project", "signalweave"]
    assert "KillMode=process\n" in text and "Restart=always\n" in text and "WantedBy=default.target" in text
    assert server.systemd == ("show-environment", "daemon-reload", f"enable {UNIT}", f"restart {UNIT}")
    assert not [a for a in server.argv if a[0] in ("sudo", "loginctl")]
    notes = server.home() / ".local/state/signalweave/signalweave"
    assert stat.S_IMODE(notes.stat().st_mode) == 0o700
    assert {stat.S_IMODE(p.stat().st_mode) for p in notes.iterdir()} == {0o600}
    assert state(server, "running.json")["wanted"] == ["api", "core", "edge", "mqtt"]


def test_install_says_which_step_needs_an_administrator_and_does_not_do_it(tmp_path, base):
    h = machine(tmp_path / "s", base)
    h.linger_on = False
    code, text = cli(h, "install")
    assert code == 0 and "ONE STEP IS LEFT" in text and "\n  sudo loginctl enable-linger " in text
    code, text = cli(h, "status")
    assert code == 1 and "sudo loginctl enable-linger" in text and "api, core, mqtt" in text
    h.linger_on = True
    assert cli(h, "status")[0] == 0 and "ONE STEP" not in cli(h, "install")[1]


@pytest.mark.parametrize("fault, says", [("postgres", "PostgreSQL"), ("volume", "no volume"), ("unit", "was not written"
                                         ), ("systemd", "service manager for this account")])
def test_install_that_cannot_work_changes_nothing(tmp_path, base, fault, says):
    h = machine(tmp_path / "s", base)
    unit = h.home() / ".config/systemd/user" / UNIT
    if fault == "postgres":
        with open(h.tmp / "signalweave.env", "a") as f:
            f.write("SW_DB_PATH=postgresql://x@y/z\n")
    elif fault == "volume":
        h.volumes.clear()
    elif fault == "unit":
        unit.parent.mkdir(parents=True)
        unit.write_text("[Unit]\n")
    else:
        h.fail["systemctl"] = True
    code, text = cli(h, "install")
    assert code == 1 and says in text
    assert not state(h, "helper.json") and (fault == "unit") == unit.exists() and not h.unit_runs


def test_a_unit_of_the_older_guide_is_named(tmp_path, base):
    h = machine(tmp_path / "s", base)
    old = h.home() / ".config/systemd/user/signalweave-server.service"
    old.parent.mkdir(parents=True)
    old.write_text("")
    assert "systemctl --user disable signalweave-server.service" in cli(h, "install")[1] and old.exists()


def test_a_path_is_one_word_for_systemd():
    assert sh.quoted('/a b/50%/"x"\\$y', True) == '"/a b/50%%/\\"x\\"\\\\$$y"'
    assert sh.quoted("PATH=/a$b") == '"PATH=/a$b"'
    with pytest.raises(su.Stop):
        sh.quoted("/a\nExecStart=/bin/x")


def test_remove_takes_the_unit_away_and_nothing_of_the_server(server):
    before = {p: p.read_bytes() for p in (server.tmp / "secrets").rglob("*") if p.is_file()}
    code, text = cli(server, "remove")
    assert code == 0 and "The server runs on" in text and up(server) == {"mqtt", "core", "api", "edge"}
    assert not (server.home() / ".config/systemd/user" / UNIT).exists() and not server.unit_runs
    assert f"disable --now {UNIT}" in server.systemd
    assert before == {p: p.read_bytes() for p in (server.tmp / "secrets").rglob("*") if p.is_file()}
    assert do(server, "backup", "--to", server.tmp / "b")[0] == 0 and not state(server, "upkeep.json")
    assert cli(server, "remove")[0] == 1 and cli(server, "status")[0] == 1


def test_run_without_an_install_from_this_folder_ends_for_good(server):
    path = server.home() / ".local/state/signalweave/signalweave/helper.json"
    su.keep(path, su.kept(path) | {"root": "/somewhere/else"})
    assert cli(server, "run")[0] == sh.NO_INSTALL
    path.unlink()
    assert cli(server, "run")[0] == sh.NO_INSTALL


def test_two_helpers_at_once(server):
    with sh.si.alone(su.state_dir(server, "signalweave")):
        code, text = cli(server, "run")
    assert code == 1 and "Another helper" in text


def test_a_signal_ends_the_loop_and_the_handlers_are_put_back(server):
    before = [signal.getsignal(s) for s in su.SIGNALS]
    server.at = server.step + 12
    assert cli(server, "run")[0] == 0
    assert server.pressed and [signal.getsignal(s) for s in su.SIGNALS] == before


# ------------------------------------------------------------------------------------------- after a reboot

def test_after_a_reboot_the_same_containers_run_again(server):
    ids = {s: c["id"] for s, c in server.services.items()}
    server.power()
    turns(server, 3)
    assert up(server) == set(ids) and {s: c["id"] for s, c in server.services.items()} == ids
    done = {" ".join(a[:2]) for a in server.argv}
    assert done <= {"podman ps", "podman start", "podman inspect"}, done  # no compose, no new container, no download
    (start,) = [a for a in server.argv if a[1] == "start"]
    assert [i.partition("-")[0] for i in start[2:]] == ["mqtt", "core", "api", "edge"]


def test_a_new_start_of_the_helper_alone_starts_nothing(server):
    server.services["api"]["running"] = False
    turns(server, 10)
    assert up(server) == {"mqtt", "core", "edge"} and server.started == 0


def test_what_somebody_stopped_stays_stopped(server):
    one = helper(server)
    turns(server, 1, one)
    server.services["edge"]["running"] = False
    turns(server, 6, one)
    assert "edge was stopped" in log(server)
    server.power()
    turns(server)
    assert up(server) == {"mqtt", "core", "api"}
    # started by hand, it counts again
    server.services["edge"]["running"] = True
    turns(server, 1)
    server.power()
    turns(server)
    assert up(server) == {"mqtt", "core", "api", "edge"}


def test_a_whole_server_that_was_stopped_stays_so_and_one_that_was_taken_down(server):
    one = turns(server, 1)
    for c in server.services.values():
        c["running"] = False
    turns(server, 6, one)
    server.power()
    turns(server)
    assert not up(server) and "Nothing ran before" in log(server)
    server.begin(OLD)
    one = turns(server, 1)
    server.services.clear()
    turns(server, 6, one)
    server.power()
    turns(server)
    assert not server.services and not [a for a in server.argv if "start" in a or a[0] == "podman-compose"]


def test_a_shutdown_is_not_somebody_who_stopped_it(server):
    """The containers and the helper are told to end at the same time, and the helper can still look once or twice."""
    one = turns(server, 1)
    for c in server.services.values():
        c["running"] = False
    turns(server, 3, one)
    server.power()
    turns(server)
    assert up(server) == {"mqtt", "core", "api", "edge"}


def test_a_command_that_stops_the_server_for_long_is_not_somebody_who_stopped_it(server):
    one = turns(server, 1)
    server.services["core"]["running"] = False
    with sh.si.alone(server.tmp / "signalweave.env"):
        turns(server, 20, one)
    server.power()
    turns(server)
    assert up(server) == {"mqtt", "core", "api", "edge"}


def test_what_needs_something_that_was_stopped_is_not_started_either(server):
    """`podman start core` would start the broker too."""
    one = turns(server, 1)
    server.services["mqtt"]["running"] = False
    turns(server, 6, one)
    server.power()
    turns(server)
    assert up(server) == {"edge"} and "core is not started: it needs mqtt, which was stopped" in log(server)
    assert state(server, "running.json")["wanted"] == ["api", "core", "edge"]  # they did run


def test_a_start_that_fails_is_tried_again_and_ends(server):
    """The address of the machine can come minutes after the helper."""
    server.power()
    server.fail["podman start"] = lambda h: (125, "cannot assign requested address") if h.clock < late else None
    late = server.clock + 120
    one = turns(server, 20)
    assert up(server) == {"mqtt", "core", "api", "edge"} and not one.starting
    server.power()
    late = server.clock + 10 * sh.GIVE_UP_S
    began = server.clock
    one = helper(server)
    while one.starting:
        turns(server, 1, one)
    assert sh.GIVE_UP_S <= server.clock - began < sh.GIVE_UP_S + 100 and "Not started: " in log(server)
    tried = sum(a[1] == "start" for a in server.argv)
    assert 45 < tried < 60, tried
    server.power()  # what never ran since is still what ran before
    late = 0
    turns(server)
    assert up(server) == {"mqtt", "core", "api", "edge"}


def test_a_person_who_stops_something_while_the_rest_waits_is_not_overruled(server):
    server.power()
    server.fail["podman start"] = lambda h: (125, "")
    server.services["core"]["running"] = server.services["mqtt"]["running"] = True
    one = turns(server, 2)
    server.services["core"]["running"] = False
    server.fail.clear()
    server.needs = {}
    turns(server, 2, one)
    assert up(server) == {"mqtt", "api", "edge"}


def test_a_service_without_a_container_does_not_hold_the_others_up(server):
    server.power()
    del server.services["edge"]
    one = turns(server, 3)
    assert up(server) == {"mqtt", "core", "api"} and one.starting
    turns(server, 40, one)
    assert not one.starting and "Without a container, so not started: edge" in log(server)


def test_podman_that_does_not_answer_is_asked_again(server):
    server.power()
    fails = [20]

    def silent(h):
        fails[0] -= 1
        return (125, "") if fails[0] >= 0 else None
    server.fail["podman ps"] = silent
    turns(server, 12)
    assert up(server) == {"mqtt", "core", "api", "edge"}


def test_a_disk_that_is_full_does_not_stop_the_start(server, monkeypatch):
    server.power()

    def full(*_):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(su, "keep", full)
    turns(server, 3)
    assert up(server) == {"mqtt", "core", "api", "edge"}


def test_the_notes_can_say_anything(server):
    path = server.home() / ".local/state/signalweave/signalweave/running.json"
    for text in ("", "[]", "{", '{"wanted": "core", "seen": 3}', '{"wanted": [1, null, ["x"]], "starting": "yes"}'):
        path.write_text(text)
        assert helper(server).wanted == set()


def test_the_log_begins_anew_before_it_is_large(server, monkeypatch):
    monkeypatch.setattr(su, "LOG_BYTES", 200)
    for n in range(20):
        sh.Log(server.tmp / "x.log", server.now).write(f"line {n}\n\nsecond")
    text = (server.tmp / "x.log").read_text()
    assert len(text) < 400 and "line 19" in text and (server.tmp / "x.log.1").stat().st_size < 400
    assert stat.S_IMODE((server.tmp / "x.log").stat().st_mode) == 0o600


# ------------------------------------------------------------------------- a power cut in the middle of a command

def upgrade(h):
    return "upgrade", "--image", NEW, "--to", h.tmp / "backups"


def halfway(h):
    """As after a power cut when the new version had just been started."""
    h.fail["build_info"] = lambda h: os._exit(9)
    pid = os.fork()
    if not pid:
        do(h, *upgrade(h))
        os._exit(0)
    os.waitpid(pid, 0)
    h.fail.clear()
    h.begin(NEW, full=True)
    assert state(h, "upkeep.json")["stage"] == "switching"


def named(h, image):
    """What the settings file says."""
    env = h.tmp / "signalweave.env"
    lines = [ln for ln in env.read_text().splitlines() if not ln.startswith("SW_IMAGE=")]
    su.si.init_secrets.replace(env, "\n".join([*lines, f"SW_IMAGE={image}\n"]).encode(), 0o600)


def test_a_way_back_waits_for_the_address_of_the_machine(server):
    server.fail.clear()
    with open(server.tmp / "signalweave.env", "a") as f:
        f.write("SW_API_BIND=192.168.1.50\n")
    halfway(server)
    server.power()
    server.address = False
    one = turns(server, 10)
    assert not up(server) and "to have the address 192.168.1.50" in log(server)
    server.address = True
    turns(server, 2, one)
    assert image_in_use(server) == OLD
    halfway(server)
    server.power()
    server.address = False  # it can have another one for good, and then the way back says what is wrong
    began, one = server.clock, helper(server)
    while state(server, "upkeep.json")["stage"] == "switching":
        turns(server, 1, one)
    assert sh.ADDRESS_S <= server.clock - began < sh.ADDRESS_S + 600


@pytest.mark.parametrize("what", ["settings", "folder", "tries", "nothing"])
def test_a_way_back_that_is_not_certain_is_left_to_a_person(server, monkeypatch, what):
    halfway(server)
    path = server.home() / ".local/state/signalweave/signalweave/upkeep.json"
    if what == "settings":
        with open(server.tmp / "signalweave.env", "a") as f:
            f.write("SW_API_BIND=0.0.0.0\n")
    elif what == "folder":
        monkeypatch.setattr(su, "GOES_ALONG", (*su.GOES_ALONG, "README.md"))
    elif what == "tries":
        su.keep(path, su.kept(path) | {"tries": sh.TRIES})
    elif what == "nothing":
        path.write_text("{")
    server.power()
    turns(server, 6)
    assert state(server, "upkeep.json").get("stage", "person") == "person"
    assert not [a for a in server.argv if a[0] == "podman-compose"]
    said = log(server)
    if what == "nothing":  # nobody knows what this was
        assert not up(server) and said.count("is not started or changed by itself") == 1
        code, text = cli(server, "install")  # not before the server runs
        assert code == 1 and "did not end" in text
    else:  # it is one version, and its data was not touched: better than no server
        assert up(server) == {"mqtt", "core", "api", "edge"}
        assert {c["image"] for s, c in server.services.items() if s != "mqtt"} == {NEW}
        assert said.count("The server is started as it is") == 1
    assert ("server_upkeep.py rollback" in said) == (what != "nothing") and "server_helper.py install" in said
    code, text = cli(server, "status")
    assert code == 1 and "server_helper.py install" in text


def test_what_was_stopped_before_an_upgrade_that_was_cut_off_is_stopped_after_it(server):
    """Compose starts all that it knows. Before, all of the server was left down for a person."""
    one = turns(server, 1)
    server.services["edge"]["running"] = False
    turns(server, 6, one)
    halfway(server)
    server.power()
    turns(server, 8)
    assert up(server) == {"mqtt", "core", "api"} and state(server, "upkeep.json")["stage"] == "ended"
    assert "Stopped again, as it was before: edge" in log(server)
    server.power()
    turns(server, 8)
    assert up(server) == {"mqtt", "core", "api"}


def test_after_a_person_has_mended_it_an_install_ends_the_wait(server):
    halfway(server)
    server.power()
    path = server.home() / ".local/state/signalweave/signalweave/upkeep.json"
    su.keep(path, su.kept(path) | {"stage": "person"})
    turns(server)
    server.begin(OLD, full=True)
    code, text = cli(server, "install")
    assert code == 1 and "names signalweave:new, and another version runs" in text and "rollback" in text
    named(server, OLD)
    code, text = cli(server, "install")
    assert code == 0 and "settled" in text and state(server, "upkeep.json")["stage"] == "ended"
    server.power()
    turns(server)
    assert up(server) == {"mqtt", "core", "api", "edge"}


def test_a_rollback_by_a_person_ends_the_wait_too(server):
    halfway(server)
    path = server.home() / ".local/state/signalweave/signalweave/upkeep.json"
    su.keep(path, su.kept(path) | {"stage": "person"})
    server.clock += 5
    assert do(server, "backup", "--to", server.tmp / "other")[0] == 0
    assert state(server, "upkeep.json")["stage"] == "person"  # a backup does not
    assert do(server, "rollback", backups(server)[0])[0] == 0
    assert state(server, "upkeep.json")["stage"] == "ended"


def test_a_command_of_a_person_is_left_alone_until_the_machine_starts_again(server):
    halfway(server)
    server.argv.clear()
    turns(server, 10)
    assert {a[1] for a in server.argv} <= {"ps"} and image_in_use(server) == NEW


def test_a_way_back_that_fails_is_tried_again_and_then_left(server):
    halfway(server)
    server.power()
    server.images[NEW] = (*server.images[NEW][:2], False, None)
    server.fail["recover"] = lambda h: (125, "Error: no")
    turns(server, 60)
    note = state(server, "upkeep.json")
    assert note["stage"] == "person" and note["tries"] == sh.TRIES, log(server)
    assert log(server).count("Going back to the version before it") == sh.TRIES


def test_a_way_back_that_needs_a_person_is_not_repeated(server):
    halfway(server)
    server.power()
    server.images[OLD] = (*server.images[OLD][:2], False, None)
    turns(server, 60)
    assert log(server).count("Going back to the version before it") == 1
    assert state(server, "upkeep.json")["stage"] == "person"


def test_a_shutdown_during_a_way_back_goes_on_after_it(server):
    halfway(server)
    server.power()
    server.images[OLD] = (*server.images[OLD][:2], False, None)  # the containers end while it waits for them
    server.fail["podman-compose"] = lambda h: os.kill(os.getpid(), signal.SIGTERM)
    one = turns(server, 1)
    assert one.stop and state(server, "upkeep.json")["stage"] == "switching"
    server.fail.clear()
    server.images[OLD] = (*server.images[OLD][:2], True, None)
    server.power()
    turns(server, 2)
    assert image_in_use(server) == OLD


def test_the_way_back_had_ended_and_only_its_note_was_lost(server):
    """The helper itself was killed, not the machine."""
    halfway(server)
    path = server.home() / ".local/state/signalweave/signalweave/upkeep.json"
    note = su.kept(path) | {"by": "start"}
    server.clock += 5
    assert do(server, "rollback", backups(server)[0])[0] == 0
    su.keep(path, note)
    turns(server, 1)
    assert state(server, "upkeep.json")["stage"] == "ended" and image_in_use(server) == OLD


def test_a_note_that_cannot_be_written_stops_the_command_before_the_server(server, monkeypatch):
    keep = su.keep

    def full(path, what):
        if path.name == su.JOURNAL:
            raise OSError(28, "No space left on device")
        keep(path, what)
    monkeypatch.setattr(su, "keep", full)
    server.started = 0
    code, text = do(server, *upgrade(server))
    assert code == 1 and "upkeep.json could not be written" in text and image_in_use(server) == OLD
    assert not server.started and "stop" not in {a[1] for a in server.argv}


def test_an_upgrade_that_ended_is_not_undone_because_the_disk_was_full_then(server, monkeypatch):
    keep = su.keep

    def full(path, what):
        if what.get("stage") == "ended":
            raise OSError(28, "No space left on device")
        keep(path, what)
    monkeypatch.setattr(su, "keep", full)
    assert do(server, *upgrade(server))[0] == 0
    server.power()
    turns(server)
    assert image_in_use(server) == NEW


def test_the_boot_is_that_of_the_kernel():
    assert len(sh.Host().boot()) == 36 and sh.Host().home().is_dir() and sh.Host().linger() in (True, False)
    assert time.time()  # the clock of the day is not used for any of this
